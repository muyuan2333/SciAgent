# SciAgent 科研多智能体协同平台

一个**可直接运行**的科研 Agent 桌面应用：输入研究目标 → 实时事件流 → 人工裁决（HITL）→ 运行完成。
界面跑在原生窗口里（WebView2），不经过浏览器；后端同源托管，无需 Docker、无需 Postgres/Redis。

## Windows 下载与源码构建

GitHub Releases 的 v1.2.2 附件包含 Windows x64 安装程序 SciAgent-Setup-1.2.2.exe
及免安装包 SciAgent-win64-1.2.2.zip。免安装版解压后运行 SciAgent/SciAgent.exe，
请保留同目录的 _internal。首次启动后可在设置里填写自己的 OpenAI 兼容模型配置。

以下命令在仓库根目录的 PowerShell 中执行。Windows 桌面包使用 Python 3.12 x64 构建。
准备 Python、Node.js（含 npm）和 Inno Setup 6 后，可运行：

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
npm --prefix apps/web ci --legacy-peer-deps
npm --prefix apps/web run build
.\.venv\Scripts\python.exe packaging/build_exe.py
.\.venv\Scripts\python.exe packaging/build_installer.py
~~~

仅用本地浏览器运行时，构建前端后执行 .\.venv\Scripts\python.exe scripts/start_server.py。
A9 编排模块的来源见 [来源说明](apps/api/orchestration/PROVENANCE.md)。

## 能做什么 / 还不能做什么

**已真实可用**

| 能力 | 实现方式 | 验证 |
|---|---|---|
| 文献检索 | PubMed / arXiv / Crossref 三源真实调用，逐源降级 | `POST /v1/academic/search`，实测 3 源共 9–15 条 |
| 引用导出 | 按 id 出 bibtex / apa / ieee / mla | `GET /v1/academic/citation` |
| 阶段内容生成 | 你配置的大模型（OpenAI 兼容） | 假模型服务验证 6/6 阶段 |
| 运行产物 | 真写 `review.md`（含参考文献）并可下载 | `GET /v1/runs/{id}/artifacts/review.md` |
| 图表 | matplotlib 出 png / pdf / svg | `POST /v1/tools/plot` |
| 关键词抽取 | TF-IDF | `POST /v1/tools/keywords/extract` |
| 事件流 / HITL / 审计 / 租户隔离 / 配额 | 平台层完整实现 | 657 项测试（`SCILOOP_ENV=ci python -m pytest apps/api/tests -q`） |
| MCP 接入 | stdio + Streamable HTTP 双传输；一键模板 / 粘贴 `mcpServers` 配置 / 自定义三路；进程树回收 | 实测 14 工具，`write_file` 4.2s 往返 |
| A2A（双向） | 服务端：AgentCard 发现 + `message/send`/`stream` + `tasks/*`；客户端：可委派外部 Agent | 真机跑通 401/状态机/HITL/SSE，见 [docs/a2a.md](docs/a2a.md) |
| 多 Agent 并行 | 同一目标同时派给多个 Agent，各自独立跑、全部结束后汇总 | 3 路真实 DAG：10.6s vs 逐个 24.7s，见 [docs/parallel-delegation.md](docs/parallel-delegation.md) |
| 高风险审批 | 授权单闭环：申请 → 裁决 → 一次性消费；参数指纹绑定，布尔位不再能绕过 | 16 项测试，见 [docs/runtime-completion.md](docs/runtime-completion.md) |
| 验证回流 | `verify` 判定分组喂给 `write`，被驳回的结论只能进「局限」 | 8 项测试，正文不再把未校验论断写成事实 |
| 长任务 | 独立线程 + 心跳 + 可取消，默认 8h；未注入 runner 直接失败 | 17 项测试，不再「睡 8 小时报成功」 |
| 多轮追问 | 复用该 run 的证据池回答追问，不重新检索；**优先用已抓到的正文**（带页码），正文放不下才退回摘要；无模型时如实拒绝 | 15 项测试，编造的引用编号会被过滤 |
| 记忆复利 | `plan` 读长期记忆、`write` 遵守偏好与约束 | 8 项测试，restricted 记忆永不注入 |
| 回边重做 | 驳回比例超阈值就重置推导产物重跑一轮，有迭代上限 | 9 项测试，证据池保留不再重复检索 |
| 复现清单 | 每次 run 落 `run_manifest.json`（模板/模型/产物 sha256/计数） | 9 项测试，下载字节与清单 hash 对账一致 |
| 语义校验 | `read` 尽力抓 PDF 正文并回写 `evidence.fulltext`；`verify` 要求 supported 给出落到原文的 `quote`，对不上降级 `partial`；引文能定位到页码 | 真机 3/3 判定正确（`SEMANTIC_VERIFY=PASS`）；`basis` 区分正文原文 / 仅摘要；页码定不到就留空 |
| 工作空间 | 按课题隔离 run / 文件 / project 记忆；**可绑定根目录**，agent 的工具调用里出现越界路径会被平台拒绝并留痕（`blocked_path`）；默认空间不限制，存量数据自动归位，删除迁回默认空间 | 18 + 24 项测试 + 真机 `EXE_VERIFY=PASS` |
| 协作式取消 | `POST /v1/runs/{id}/cancel`，`runs.status='cancelled'` 唯一真相源，节点边界自查 | 前端停止/重跑；A2A `tasks/cancel` 共用同一标志 |
| 节点级回边 | 证据类节点复用，只重做推导链，沿 `depends_on` 传播闭包 | 14 项测试；前端事件时间线展示复用/重做节点 |
| 角色间消息 | `agent_messages` 只追加表 + 信箱；`review` 会把被反驳的论断抛给作者角色、收回复再落库，`review_report.json` 带完整会话 | 11 项测试；无模型时不生成回复（不代填立场） |
| 云端沙箱对接 | `apps/api/sandbox.py` 只做客户端：`/v1/tools/sandbox/status|execute`，`compute` 用沙箱独立复算统计量并逐项对账 | 14 项测试；见 [docs/sandbox.md](docs/sandbox.md) |
| MCP 资源与提示词 | `tools` / `resources` / `prompts` 三组全接：资源按 URI 取正文、提示词带参渲染；「server 没声明」与「连接坏了」分开上报，空 capability `{}` 不算不支持 | 13 项测试（含 `--tools-only` 负例）；真机四端点全通；插件市场内可点开看内容 |

**仍属未完成（按当前排期）**

| 项 | 现状 |
|---|---|
| 阶段编排 | A9 编排引擎已默认接入（真实拆解 + 11 种 TaskKind 节点执行）；`demo_executor.py` 仅作兜底，按固定阶段推进，不是真实研究规划 |
| 「算 / 做」 | `compute` 统计证据池元数据；配好 `SCILOOP_SANDBOX_URL` 后会把同一组统计交给**云端沙箱独立复算**并逐项对账（不一致就发 `format.issue`，不悄悄用本地值）。**不内置**执行环境（安全边界），未配置时如实标注；仿真/参数扫描仍未做 |
| 读全文 | 抓取仍是「尽力而为」：抓到才回写正文，抓不到退回摘要并在 `basis` 留痕。引文可定位页码；**多轮追问已优先用正文**（标页码，正文放不下才退回摘要）；**仍缺**按页浏览界面 |
| A2A push notification | message/task 双向已接，`tasks/cancel` 做协作式抢占；服务端主动推送（webhook 回调）仍返回 -32003 |
| DAG 内部并行 | 节点共享 `RunContext`，并发即无锁写，故顺序执行；跨 Agent 并行已支持（[docs/parallel-delegation.md](docs/parallel-delegation.md)） |
| 研究质量评测 | `eval/run_eval.py` 已落地第一档**离线自洽性**评测（产物齐全 / 清单对账 / 引用可溯源 / 数字自洽 / 校验留痕），`test_eval_checks.py` 防橡皮图章；人工标注集与 recall@k / 论断正确率等**研究质量指标仍未做** |
| 多智能体 | 角色分工与 `assignee` 派发真实生效（A9 registry 打分选人），跨 Agent 并行已支持；**角色间协商**已在 `review` 节点落地（见上方「已真实可用」） |
| 模型参数微调 | 书生系列适配规划见 [docs/shusheng-finetune-plan.md](docs/shusheng-finetune-plan.md)；**本轮不训练**，仅保留方案 |

---

## 快速启动（源码方式）

---

## 桌面应用（免装 Python）

```
dist\SciAgent\SciAgent.exe
```

双击即开**原生窗口**（无地址栏、无标签页）。数据与配置落在 `%LOCALAPPDATA%\SciAgent`，
关窗口即停服务。参数：`--port` / `--data-dir` / `--browser`（排障用）/ `--headless`（仅起服务）。

重新构建（含冒烟验证）：

```bash
pip install pyinstaller pywebview
python packaging/build_exe.py
```

打包细节与踩坑记录见 [docs/桌面应用打包.md](docs/桌面应用打包.md)。

---

## 不做静默兜底

问得不对时，系统**不会**套个模板硬跑一份看起来正常的综述，而是直接告诉你为什么不行、
该怎么问：

| 情况 | 回应 |
|---|---|
| 太短 / 纯寒暄（"你好"）/ 只有动作没对象（"帮我查一下"）/ 超长 | 拒绝执行 + 给出可照抄的改写示例 |
| 配了模型但拆不出任务 | 拒绝执行 + 附模型输出摘录与排查方向（测试连接 / 关闭思维链） |
| 没配模型 | 走内置演示模板，并在界面标明是演示 |

被拒绝的运行是 `failed / refused` 状态，事件里带 `format.issue(suggestion=…)`，
你能看到具体原因与建议，而不是一份与问题无关的报告。

## 文档

| 文档 | 说明 |
|---|---|
| [docs/技术文档.md](docs/技术文档.md) | **完整技术文档**：架构、流程、核心机制、数据模型、安全、测试、限制 |
| [docs/介绍视频文案.md](docs/介绍视频文案.md) | 3 分钟演示视频的分镜与旁白 |
| [docs/API_DOCUMENTATION.md](docs/API_DOCUMENTATION.md) | 接口清单（132 个路由） |
| [docs/WORKLOG.md](docs/WORKLOG.md) | 施工记录：每批做了什么、验证命令与实测输出 |
| [docs/完成度复核报告-2026-11-10.md](docs/完成度复核报告-2026-11-10.md) | 已完成 / 未完成 / 未验证的清单 |

转 PDF：`python packaging/build_pdf.py docs/技术文档.md --out dist/技术文档.pdf`
（走系统 Edge 的 headless 打印，零新增依赖；生成后会用 pypdf 校验页数与中文可抽取）

## 交付物：三种形态

| 形态 | 产物 | 用途 |
|---|---|---|
| 安装包 | `dist/SciAgent-Setup-1.2.2.exe` | 给最终用户双击安装：免管理员、有卸载项、不删用户数据 |
| 免安装包 | `dist/SciAgent-win64-1.2.2.zip` | 解压即用，适合放 U 盘/共享盘 |
| **源码分类包** | `dist/source-bundles/*.zip`（7 个，共 1.6 MB） | 评审/交接用，按模块分类，见下 |

### 源码分类包

```bash
python packaging/build_source_bundles.py   # 重新生成
```

| 包 | 内容 |
|---|---|
| `01-后端平台.zip` | FastAPI 装配、路由、领域服务、安全、事件流 |
| `02-编排引擎.zip` | A9 多智能体：拆解/拓扑执行/节点/仲裁/角色间消息（含 vendor） |
| `03-知识库与记忆.zip` | 文献库、引用解析、导出、跨轮记忆 |
| `04-插件与检索连接器.zip` | MCP/A2A/webhook 运行时、路径围栏、学术检索、关键词工具 |
| `05-前端.zip` | React + TS 源码与构建配置（不含 node_modules） |
| `06-文档与契约.zip` | docs/、根目录说明、`requirements*.txt` |
| `07-测试·验证·部署.zip` | 后端测试、离线评测、真机验证脚本、Docker/Nginx、打包脚本 |

包内路径保持**相对仓库根**，多个包叠放到同一目录即可还原工程；
每个包内含 `本包说明.md`，`dist/source-bundles/源码包清单.md` 是总清单，
`SHA256SUMS.txt` 可校验完整性。

**排除项**（脚本里断言，不靠自觉）：`node_modules/`、`build/`、`dist/`、`data/`、
`.env`、`config.json`、`*.secret`、`*.db`。

**还原验证**：把 7 个包解压到空目录后跑
`SCILOOP_ENV=ci python -m pytest apps/api/tests -q` → **780 passed**。

## 打包给别人的注意事项

可移植性检查（硬编码路径/端口/密钥、字体、绑定地址）见 [docs/portability-check.md](docs/portability-check.md)。
要点：数据写在 `%LOCALAPPDATA%\SciAgent`、端口自动避让、密钥每机独立生成；未配置模型时内容为演示文案；MCP stdio 模板需要 Node.js。

## 配置模型 API

首次启动是「未配置模型」状态：流程能跑通，但阶段内容用的是内置演示文案。
点右上角 **未配置模型** → 填 Base URL / 模型名 / API Key → **保存** → 徽标变「模型已接入」，
之后新建的运行就由真实模型生成。

| 项 | 说明 | 示例 |
|---|---|---|
| API Base URL | OpenAI 兼容端点，**以 `/v1` 结尾** | `https://api.deepseek.com/v1` |
| 模型名 | 服务商给的模型 ID | `deepseek-chat` |
| API Key | 只写本机配置文件，接口返回一律掩码 | `sk-…` |

内置了几个「快速填充」（商汤日日新 / OpenAI / DeepSeek / 本地 Ollama）。
点**测试连接**会真调一次模型，成功显示延迟与回复，失败显示具体原因。

配置文件位置：`%LOCALAPPDATA%\SciAgent\config.json`（源码运行是 `data/config.json`）。
也支持环境变量兜底：`SCILOOP_LLM_API_KEY`（或 `SHUSHENG_API_KEY`）、`SCILOOP_LLM_BASE_URL`、`SCILOOP_LLM_MODEL`。

> 安全：`api_key` 只落本机文件（权限 0600），`GET /v1/settings` 永远返回掩码，
> 前端把掩码值回传时会被忽略，不会把 `sk-****` 写成真 key。

---

## 源码方式运行（开发用）

```bash
cd sciagent
python scripts/start_server.py     # → http://127.0.0.1:8000
```

首次使用若前端产物缺失，先构建一次：

```bash
cd apps/web && npm install --legacy-peer-deps && npm run build && cd ../..
```

> 默认使用 SQLite（`data/local.db`）+ 进程内事件总线，**不需要任何外部依赖**。

---

## 你会看到什么

| 区域 | 内容 |
|------|------|
| 左栏 | 研究目标输入、示例目标、运行列表（本地留存） |
| 中栏 | 阶段进度条 + 实时事件流（阶段分隔、模型增量、引用置信度、审计记录） |
| 右栏 | 人工裁决卡片（批准 / 编辑后放行 / 驳回）、已裁决记录、运行指标 |
| 顶栏 | 连接状态（实时/重连/关闭）、租户与用户、演示执行器标识 |

一次完整运行的事件序列（实测 31 条）：

```
run.started → stage.changed(intake) → llm.delta ×N
           → stage.changed(plan)    → llm.delta ×N
           → stage.changed(retrieve)→ citation.resolved ×3 (PubMed/arXiv/Crossref)
           → stage.changed(compute) → llm.delta ×N
           → hitl.request(pending)  ← 前端弹出裁决卡片，流程在此阻塞
           → hitl.request(decided)  ← 点击批准/驳回后写入
           → stage.changed(write)   → stage.changed(review)
           → node.finished(artifact) → run.finished
```

---

## 关键设计（避免误解）

**1. A9 编排引擎已默认接入**
`apps/api/orchestration/` 是真实执行器：模型拆解生成 DAG、11 种 TaskKind 节点全部实现、
支持阻塞 / 降级 / HITL 闸门、节点级回边与冲突仲裁；`vendor/` 是共享根
`agent/orchestrator/` 的逐字副本，改逻辑要回共享根改再整体覆盖，不要在 vendor 里改。
`demo_executor.py` 只在 A9 未启用时兜底，按固定阶段推进，事件 `node` 带 `demo.` 前缀。

开关：`SCILOOP_ORCHESTRATOR=1`（dev 默认开）、`SCILOOP_ORCH_HITL=0` 关闸门、
`SCILOOP_DECOMPOSE=offline|llm` 切拆解模式、`SCILOOP_DEMO_EXECUTOR=1|0` 退回演示。
两个执行器共用 v1 事件契约，前端靠 `node` 前缀区分，切换执行器无需改前端。

**2. 开发登录，仅限非生产**
浏览器无法自行签发 HMAC Bearer，故补了 `POST /v1/auth/dev-login`。
生产环境（`SCILOOP_ENV=prod`）默认 403，需接正式身份提供方或显式 `SCILOOP_ALLOW_DEV_LOGIN=1`。

**3. 事件流用 fetch 而非 EventSource**
后端逐帧发送命名事件（`event: llm.delta`），`EventSource.onmessage` 收不到；
且需要携带 `Authorization` 头。前端用 `fetch + ReadableStream` 自行解析 SSE 帧，
支持 `last_event_id` 断点续推与 410 后走 `/events/history` 重建水位。

**4. llm.delta 有三种载荷形态**
`{delta:{text}}`（单帧）、`{deltas:[...]}`（r3 批压缩展开）、`{text,frame_count}`（聚合视图），
前端统一兼容，否则界面会一片空白。

---

## 验证

```bash
# 后端全量测试
SCILOOP_ENV=ci python -m pytest apps/api/tests -q
# → 132 passed, 0 failed（约 80s）

# UI 端到端（真实浏览器点「批准」，需先启动服务与调试端口）
chrome --headless=new --remote-debugging-port=9222 --user-data-dir=/tmp/cdp about:blank
node scripts/ui_e2e_check.js http://127.0.0.1:8000 9222
# → stage=done 事件=32 run.finished=true / ✅ UI 端到端冒烟通过
```

`ui_e2e_check.js` 会创建运行、等 HITL 卡片、点「批准」、等界面徽标变「已完成」，
再回查后端 `stage=done` 与 `run.finished` 事件，并输出整页截图。

---

## 目录结构

```
sciagent/
├── apps/
│   ├── api/                 # 平台后端（A3）
│   │   ├── app.py           # 应用工厂：CORS/错误体/SPA 托管
│   │   ├── events.py        # 事件总线：r3 批压缩 + Redis TTL
│   │   ├── security.py      # Bearer 票据 + SSE ticket
│   │   ├── routes/          # runs/auth/tasks/jobs/kb/literature/...
│   │   └── services/        # runs/jobs/tasks + demo_executor
│   └── web/                 # 前端（React + TS + Tailwind）
│       └── src/
│           ├── api/client.ts        # 严格对齐后端的客户端
│           ├── hooks/useRunStream.ts# 历史回放 + SSE 续推 + HITL 派生
│           └── components/          # HitlCard / EventTimeline / ...
├── connectors/  kb/  plugins/  tools/   # 科研能力与连接器
├── infra/docker/            # 容器部署（可选）
├── scripts/                 # start_server.py / ui_e2e_check.js
└── docs/                    # 契约与交付文档
```

---

## 主要接口

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/v1/auth/dev-login` | 开发登录，返回 Bearer（非生产） |
| GET | `/v1/auth/me` | 当前租户/用户/角色 |
| POST | `/v1/runs` | 创建运行（幂等键、配额） |
| GET | `/v1/runs/{id}/state` | 状态快照（来自 Checkpointer） |
| POST | `/v1/runs/{id}/sse-ticket` | SSE 短期票据 |
| GET | `/v1/runs/{id}/events` | SSE 逐帧推送，`last_event_id` 续传 |
| GET | `/v1/runs/{id}/events/history` | 历史回放 |
| POST | `/v1/runs/{id}/approve` | `decision=approve\|reject\|edit` + patch |
| GET | `/v1/runs/{id}/artifacts/{name}` | 下载产物（`review.md`，需 Bearer） |
| POST | `/v1/academic/search` | 多源文献检索（PubMed/arXiv/Crossref，逐源降级） |
| GET | `/v1/academic/citation` | 按 id 导出引用（bibtex/apa/ieee/mla） |
| GET | `/v1/settings` | 读模型配置（key 掩码） |
| PUT | `/v1/settings` | 写模型配置（需 admin） |
| POST | `/v1/settings/llm/test` | 真调一次模型验证连通 |

科研工具：`/v1/tools/keywords/extract`（TF-IDF）、`/v1/tools/plot`（png/pdf/svg）。

```bash
# 检索示例
curl -X POST http://127.0.0.1:8000/v1/academic/search \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -d '{"query":"machine learning drug discovery","limit":5}'
# → {"count":15,"per_source":{"pubmed":5,"arxiv":5,"crossref":5},"results":[...],"errors":{}}
```

---

## 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `SCILOOP_ENV` | 必填 | `dev` 开演示执行器与开发登录；`prod` 全部关闭 |
| `SCILOOP_DB_DSN` | 空（sqlite） | 生产必须 `postgresql://` |
| `SCILOOP_REDIS_URL` | 空 | 配置后事件同时投递 Redis Stream |
| `SCILOOP_TOKEN_SECRET` | dev 占位 | 生产必须替换 |
| `SCILOOP_DEMO_EXECUTOR` | dev=1 | 演示执行器开关 |
| `SCILOOP_CORS_ORIGINS` | localhost:5173 | 同源部署时无需配置 |
| `SCILOOP_SANDBOX_URL` | 空 | 云端沙箱基址；不配则代码执行能力不可用（`compute` 只本地统计） |
| `SCILOOP_SANDBOX_TOKEN` | 空 | 沙箱 Bearer token；只进请求头，不回传前端 |
| `SCILOOP_SANDBOX_TIMEOUT` | 30 | 单次执行超时秒数（上限 300） |
| `SCILOOP_SANDBOX_ALLOW_LOOPBACK` | 0 | 仅测试：允许连本地沙箱，线上别开 |

---

**版本**：v1.2（前端接通真实契约，全链路可跑）
**更新**：2026-11-08

## 开源许可

SciAgent 项目代码采用 [MIT License](LICENSE)。第三方依赖适用各自的许可证，Windows 下载包附有第三方许可说明。
