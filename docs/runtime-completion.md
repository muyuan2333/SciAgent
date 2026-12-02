# 运行时补全：HITL 授权单 / 验证回流 / 长任务

这三项的共同点是：**零件早就有，但没装到车上**，或者装上了却不生效。
下面按「改造前的真实状态 → 改了什么 → 怎么验证」写。

---

## 1. 插件高风险工具：从「一律拒绝」到真的能审批

### 改造前

`app.py` 的 HITL 门对 `risk=high` 一律返回 False，代码注释自己写着
「本任务未实现该端点，故 high 风险一律被拒绝」。同时 `invoke()` 有个
`hitl_approved: bool` 参数——**传 true 直接跳过闸门**。

所以当时的状态是：审批功能等于没有，而绕过审批的开关人人可用。

### 改造后

授权单模型，三态流转：

```
POST /v1/plugins/{id}/hitl-request   → pending
POST /v1/plugins/hitl/{rid}/decide   → approved / rejected
POST /v1/plugins/{id}/invoke         → 带 hitl_request_id，校验通过后 consumed
```

**gate 校验五项**（`apps/api/app.py:_hitl_gate_for`）：

| 校验 | 为什么 |
|---|---|
| 租户 | 跨租户的授权单不能通用 |
| 插件 + 工具 | 批准 A 插件的 A 工具，不能拿去执行 B |
| **参数指纹** | 批准「删 users 表」不能拿去删 orders 表 |
| 有效期 | 默认 10 分钟，过期自动置 `expired` |
| 一次性 | 条件 UPDATE `AND status='approved'` 消费，并发下不会双花 |

`hitl_approved` 布尔位保留但**不再能放行**，只用来区分报错文案：
没申请 → `HITL_REQUIRED`，申请了但无效 → `HITL_GRANT_INVALID`。

### 四眼原则

`SCILOOP_HITL_FOUR_EYES=1` 时禁止申请人批准自己的单。默认关闭——
本地单人使用时开着会把自己锁死。默认放行但响应里带 `self_approved: true`，审计留痕。

### 验证

```
pytest apps/api/tests/test_plugin_hitl.py -q  → 16 passed
  · 只传 hitl_approved=True 而无授权单 → 400，且 handler 未被调用
  · 批准后执行一次成功；同一张单第二次 → 400，handler 调用次数仍是 1
  · 批准 {"table":"users"} 拿去执行 {"table":"orders"} → 400
  · 批准 drop_table 拿去执行 wipe_disk → 400
  · 过期单 → 400 且状态置 expired
  · 非 admin 裁决 → 403；别的租户看不到也裁决不了
  · 四眼开启时自批 → 403
  · 审计里有 plugin.hitl.approve 与 plugin.hitl.consume
```

---

## 2. 验证结果回流到正文

### 改造前

`verify` 节点把判定结果写进 `ctx.verified_claims`——**只有 claim_id 的 set**，
丢掉了 verdict 和理由。`write` 节点则只读 `ctx.claims[:8]`，完全不看验证结果。

结果是：校验白跑，被判定 `contradicted` 的论断照样写成事实。这比"没校验"更糟，
因为界面上显示"已校验"。

### 改造后

* `RunContext` 新增 `claim_verdicts: dict[claim_id, {verdict, reason, mode}]`；
* `verify` 除了更新 id 集合，还把完整判定写进 `claim_verdicts`；
* `write` 按 verdict 分组，提示词里四段分开：

```
【已通过校验·可写成确定结论】
【证据部分支持·须写明强度有限】
【未通过校验或被反驳·禁止当作结论，只能写进「局限」并说明】
【未经校验·不得断言】
```

硬约束写进提示词：只有第一段可以写成确定结论，第三段必须进「局限」并说明哪条被驳回。
无模型分支同样按这个规则生成正文，并把被驳回的论断与理由列进「局限」。

有被驳回论断时发 `format.issue`（node=`a9.write`），事件流里能看到降级了哪几条。

### 验证

```
pytest apps/api/tests/test_verify_to_write.py -q  → 8 passed
  · verify 后 ctx.claim_verdicts 里 c1=supported、c2=contradicted
  · write 的提示词里，"甲结论" 只在【已通过校验】段，"乙结论" 只在【被反驳】段
  · 提示词含「只有【已通过校验】的论断可以写成确定结论」
  · 被驳回时发出 format.issue，payload 含 c2
  · 无模型时绝不判出 supported（有 DOI ≠ 论断成立），c2 判 unsupported
```

---

## 3. 长任务：从「假装成功」到真的执行

### 改造前（比"未接线"更糟）

`LongRunWorker._run` 接收了 `runner` 参数，**但从未调用它**。它自己：

```python
for hour in range(total_hours):        # 8 小时
    report(progress, "运行中 - 第 N 小时", "继续执行任务")
    time.sleep(60)
self._settle(..., "succeeded", result={"ok": True})
```

睡满 8 小时、每小时报一次进度、最后报成功——**什么活都没干**。
而且 `app.py` 压根没实例化它，所以连这个假成功都跑不到。

### 改造后

* `_run` 真的执行 `runner(tenant_id, is_cancelled, report)`，按返回值结算：
  `{"cancelled":True}`→cancelled，`{"error":...}`→failed，`{"timeout":True}`→failed，其余→succeeded；
* **runner 为 None 直接 failed**，错误信息写「拒绝空跑」——宁可失败，不给假成功；
* 新增 `shutdown()`：给在跑的线程发停止信号并限时 join，进程能正常退出；
* `runners.py` 注册表 + `run_tracker` runner：跟踪一个已存在的 run 到终态，
  进度来自**真实 run 状态**（stage→progress 映射），不是按时钟硬算；
* 路由：`POST /v1/longrun/jobs`、`GET /v1/longrun/jobs/{id}`、`POST .../cancel`、`GET /v1/longrun/kinds`；
* 开关 `SCILOOP_LONGRUN`：显式优先，否则仅 dev 开（ci/test 不该为了验证 8 小时任务而多线程常驻）；
* `/healthz.checks.longrun.mode` 暴露 `on|off`。

### 验证

```
pytest apps/api/tests/test_longrun_wiring.py -q  → 17 passed
  · runner=None → state=failed，error 含「拒绝空跑」
  · runner 返回 error → failed；返回 {"ok":True} → succeeded
  · runner 上报 progress=0.5/stage=half → 落库
  · shutdown() 能让在跑的 job 收敛为 cancelled
  · 未注册 kind → 400「未注册的长任务类型」
  · 他人 run_id → 404；功能关闭 → 409 而非 500
  · 真机：提交 run_tracker 跟踪一个 done 的 run → succeeded
```

---

## 顺序提醒（读代码时容易踩）

这三个模板里 **verify 都在 write 之前**（靠 `depends_on` 约束），
所以回流不需要改拓扑：

| 模板 | verify 位置 | write 依赖 |
|---|---|---|
| default | 第 3 个节点 | `[2,3]` |
| literature_review | 第 5 个节点 | `[4,5]` |
| experiment_analysis | 第 4 个节点 | `[3]` |

如果将来有模板把 write 放在 verify 前面，回流会拿不到 `claim_verdicts`——
那时 `write` 会把所有论断都当「未经校验」，正文会明显变保守（而不是悄悄当事实写）。

---

# 第二批：多轮追问 / 复现清单 / 记忆进 run / 回边重做

上一批补的是「有零件没装车」，这批补的是「科研闭环缺的环节」。

## 4. 多轮追问

**改造前**：`runs.py` 里没有任何继续对话的入口，一轮跑完就结束，问「第二点再展开说说」没地方问。

**现在**：`POST /v1/runs/{id}/followup`、`GET /v1/runs/{id}/followups`。

- 复用该 run **已检索到的证据与引用**，不重新检索、不推进 DAG；
- 追问历史（最近 3 轮）进上下文，`turn` 递增；
- **没模型就如实说没模型**（返回 `answered: false`），不拼一段像答案的话；
- 引用只保留回答里真的出现、且能对回证据池的编号——模型编的 `[99]` 会被过滤。

| 测试 | 断言 |
|---|---|
| `test_says_no_model_instead_of_faking` | 无模型时 `answered=false` 且提示去设置里配 |
| `test_out_of_range_citation_filtered` | `[1]` 保留、`[99]` 丢弃 |
| `test_prompt_carries_evidence_and_body` | 提示词含研究目标、Paper A、证据池条数、禁止编造 |
| `test_model_failure_is_error_not_fake_answer` | 模型异常 → 500，且**不落库**（不留空答案） |
| `test_other_tenant_cannot_ask` | 跨租户 404 |

## 5. 复现清单（run_manifest.json）

**改造前**：无 `run_manifest.json`、无 seed、无 prompt 版本；产物 `sha256` 字段一直是空的。

**现在**：每个 run 结束时写 `run_manifest.json` 并登记成产物：

- 输入（goal / constraints / brief / kb_ids）、模板名、拆解模式（offline|llm）；
- 模型标识：**只留 provider 主机名 + model + temperature，绝不写 api_key**；
- 每个产物的 `size_bytes` 与 `sha256`（文件被改过就能发现）；
- 计数（evidence / citations / claims / verified / events / artifacts）与起止时间。

`register_artifact` 现在会在 `sha256` 为空时**现算**——留空等于给一个看起来有、实际没用的字段。

```
GET /v1/runs/{id}/manifest   # 有落盘文件就返回它，没有就现场组装
```

测试里有一条专门对账：`test_artifact_download_matches_manifest_hash` ——
清单说产物是什么 hash，下载接口返回的字节算出来必须一致。

## 6. 记忆进 run（跨轮复利）

**改造前**：`MemoryService` 有 `iter_for_context` 这类读方法，但 `orchestration/` 里**零引用**。
记忆只写不读，跨轮次从不复利。

**现在**：`plan` 节点开头读记忆，`write` 消费。

- 只走 `iter_for_context`——它已过滤 restricted / 过期 / superseded，并在 sensitive 上脱敏。
  绕过它自己查表等于把隐私约束丢掉；
- 相关性：目标与记忆做词面比对（英文按词、中文按 bigram），
  但 **preference / constraint 类型无条件注入**——偏好和约束天然适用于所有 run；
- 命中时发 `stage.changed`(a9.plan, status=memory_loaded) 并记 note，注入条数可见。

测试覆盖：相关记忆注入、无关 finding 不注入、preference 无条件注入、
restricted 记忆永不注入、`ctx.memory=None` 时不报错。

## 7. 回边重做（「验不过就重写」）

**改造前**：`graph.py` 单趟执行，verify 的判定只影响一次成稿，不达标也不会重做。

**现在**：`executor._maybe_replan` 在 DAG 跑完后做质量裁决：

| 条件 | 行为 |
|---|---|
| 驳回比例 ≥ `SCILOOP_REPLAN_RATIO`（默认 0.5）且论断 ≥ 2 条 | 重置推导产物，重跑一轮 |
| 论断太少 / 比例未达标 / 上游没 completed | 不再重做，发 `settled` |
| 达到 `SCILOOP_MAX_ITERATIONS`（默认 2，上限 3） | 强制停止 |

**重置范围是刻意的**：清 `claims` / `verified_claims` / `claim_verdicts` 与
`review.md`、`analysis.json`，**保留 evidence / citations**——重跑不该再打一遍外部检索源
（那些调用有配额，也会让同一 run 的证据前后不一致）。

代价与取舍：这是「整趟重跑」而非精确回边，read/verify/write 会再跑一遍。
精确回边需要节点级依赖控制，属于改 topology 契约，这次没做。

## 还剩下的（如实标注）

| 项 | 状态 |
|---|---|
| 计算沙箱 | 未做。`compute` 仍只统计证据元数据，没有代码执行/仿真/参数扫描 |
| 评测集 | 未做。无 `eval/`、无指标口径 |
| 读全文 | 未做。仍只到摘要（600 字符、每批 5 篇），不抓 PDF |
| 分子结构编辑 | **已删除**（2026-11-10）：端点只返回写死的示例 SMILES、从未注册，留着等于给假接口留位置 |

---

# 第三批：读全文 / 评测

沙箱（计算执行环境）用户尚未确定，本轮跳过，只做不依赖沙箱的两项。

## 8. 读全文（PDF）

**改造前**：`read` 节点只喂 600 字摘要。摘要几乎不写样本量、失败案例、局限性——
而这恰恰是综述最该引用的部分，也是「只会说好话」的根因之一。

**现在**：`orchestration/fulltext.py` + `read` 节点接入。

| 约束 | 值 | 说明 |
|---|---|---|
| 每 run 最多抓 | `SCILOOP_PDF_MAX_PER_RUN`（默认 3）篇 | 全文是锦上添花，不能把 run 拖成十分钟 |
| 单篇上限 | `SCILOOP_PDF_MAX_BYTES`（默认 12MB） | 按 Content-Length 先挡一次，再读 max+1 判断 |
| 抽取后截断 | `SCILOOP_PDF_MAX_CHARS`（默认 12000） | 喂给模型的正文长度 |
| 缓存 | `artifacts/_fulltext_cache/<sha1(url)>.txt` | 同一篇不二次下载 |
| 关闭开关 | `SCILOOP_PDF_FULLTEXT=0` | 完全关掉 |

**三条红线**（都有测试）：

1. **SSRF**：只接受 http/https，拒绝 `127./10./172.16-31./192.168./169.254.` 与 localhost。
   这个功能的 URL 来自检索结果（外部输入），不挡就是给了个内网探测器。
   测试环境要放行环回必须显式设 `SCILOOP_PDF_ALLOW_LOOPBACK=1`。
2. **失败降级**：非 PDF 响应（出版社落地页）、超大、扫描件无文本、下载失败——
   一律 `ok=False` + 原因，调用方退回摘要，**不返回空串冒充成功**。
3. **留痕**：抓到几篇、每篇为什么失败，写进 `NodeResult.data.fulltext`；
   成功时发 `tool.result`(a9.read, tool=pdf.extract)。claim 的 `extraction` 字段
   会区分 `llm_from_fulltext` / `llm_from_abstract`，事后能查一条论断是读正文得出的还是只看摘要。

```
pytest apps/api/tests/test_fulltext.py -q  → 20 passed
```

## 9. 评测（离线一致性，第一档）

### 为什么不是 recall/F1

仓库里没有可宣称的人工标注集（query → 期望文献对）。造一份假的标注集，
出来的数字好看但没意义——那正是 README 里早先被批评的「编造覆盖率」同类问题。

所以第一档做**自洽性评测**：不需要标注数据，能自动跑，抓的是真的会出错的地方。

### 五项检查

| 检查 | 抓什么 |
|---|---|
| `ARTIFACT_MISSING` | review.md / references.bib / analysis.json / run_manifest.json 是否齐全 |
| `MANIFEST_HASH_MISMATCH` | 清单声明的 sha256 与文件实际 hash 是否一致（产物被改过就能发现） |
| `CITATION_UNTRACEABLE` | bib 里每条是否都有 DOI 或 URL |
| `COUNT_MISMATCH` | 正文「命中 N 条」是否等于 `analysis.json` 的 `n_evidence` |
| `VERDICT_MISSING` | 有论断却没有任何校验记录（verify 没跑或被绕过） |

### 用法

```bash
SCILOOP_ENV=ci python eval/run_eval.py              # 3 个内置 goal，真打检索源
SCILOOP_ENV=ci python eval/run_eval.py --no-network # 用固定检索结果，可离线回归
SCILOOP_ENV=ci python eval/run_eval.py --json out.json
```

退出码非 0 表示有不一致项。

### 评测自身也要被评测

`test_eval_checks.py`（7 项）故意把产物改坏，确认每类问题都能被抓到——
否则这个评测就是橡皮图章。包括：篡改产物内容 → `MANIFEST_HASH_MISMATCH`、
删 bib 的 DOI → `CITATION_UNTRACEABLE`、抹掉校验留痕 → `VERDICT_MISSING`。

### 顺手修的一个污染问题

写评测时发现：`apps/api/tests` 一直没隔离产物目录，实测用户
`%LOCALAPPDATA%/SciAgent/artifacts` 下堆了 **921 个** run 目录，全是测试产物。
新增 `apps/api/tests/conftest.py` 在收集阶段强制把 `SCILOOP_DATA_DIR` 指向临时目录
（用强制赋值而非 `setdefault`，外部设过也要盖掉），进程退出时清理。
验证方式：跑测试前后数一下 AppData 目录数，`921 → 921` 不再增长。

**已存在的 921 个目录没有自动删**——那是用户数据目录，里面可能混着真实 run 的产物，
要不要清理由用户决定。

### 现在还没有的

| 项 | 说明 |
|---|---|
| 质量评测（recall@k / 论断正确率） | 需要人工标注集，不是代码问题 |
| 计算沙箱 | 用户尚未确定执行环境；`compute` 仍只统计元数据 |
| fan-in 语义冲突合并 | 并行委派的结果目前只按路标拼接，不判断多路结论是否矛盾 |

---

# 第三批：可控性（取消） + 记忆复利闭环 + 前端控制

## 1. 协作式取消（此前只有 A2A 的「只标记不抢占」）

- 新增 `POST /v1/runs/{id}/cancel`：`RunService.cancel` 用条件 UPDATE 把
  `runs.status` 置 `cancelled`（只允许 queued/running/waiting_hitl），
  同时把该 run 未收敛的 tasks 投影成 cancelled，写审计 `run.cancel`。
- **真相源只有 DB 状态**：执行线程不能强杀，A9 `TaskGraph` 在**每个节点边界**
  自查；HITL 闸门最长 900s 的等待循环每轮自查，取消后立刻返回；
  `DemoExecutor` 在阶段边界自查；`_maybe_replan` 取消后不再空转重跑。
- **终态保护**：两个执行器的 `_set_status` 都加了「内存检查 + SQL
  `AND status<>'cancelled'`」双保险，后台线程不会把 cancelled 改回去。
- 事件零新增类型：`run.finished`（`status=cancelled`）+ `stage.changed`（`a9.cancel`）。
  顺带修掉 A2A `tasks/cancel` 原来写 `"run.cancelled"` 的 bug——该类型不在
  冻结事件表里，`validate_event` 抛错被 `except` 吞掉，那帧终态从未落库。
- 幂等：终态调用返回当前状态、不覆盖、不发第二帧；重复取消靠事件键收敛。
- 前端：`api.cancelRun()` + `ChatArea` 运行中「停止」/终态「重跑」（同 goal
  新建 run，不复用 run_id），`LeftSidebar` 状态码中文化。

## 2. 记忆复利终于有上游了

上一批只做到「plan 读记忆、write 消费」，但 `MemoryService.put` 在编排里
仍是零调用——库里不会自动多出一条，跨轮复利得手动 PUT。本批补上：

- 新模块 `apps/api/services/memory_bridge.py`，`_finalize` **仅对 completed** 调用。
- `finding`：verify=supported → `status=verified`；可溯源 partial →
  `status=candidate` 且 text 前缀写明「未做语义校验」（无模型时 verify 只产
  partial，只收 supported 会让离线配置下回流永远空转）。被驳回 / 不可溯源 /
  未校验的一律不写。
- `constraint`：用户 `brief.constraints` 的显式键值；顺带修了顶层 constraints
  以前只进 `state_json`、编排读 `brief_json` 从来看不到的问题。
- key 由内容派生、value 只放稳定字段（跨 run 幂等且不触发 content conflict）；
  `source_run_id` 走 `put` 正式参数；敏感键名在渲染 text 前就 `scrub`；
  事件 `a9.memory.write` 如实回报 written/skipped；失败只记录不拖垮 run。
- `test_memory_bridge.py::test_09` 直接验证闭环：本轮写完，下一轮
  `_load_memories()` 真能读到刚写的 2 条。

## 3. 顺手补的工程项

`PluginRuntime._rate_windows` 加 `_rate_lock`（`setdefault` + 裁剪 + `append`
原本非原子，FastAPI 线程池并发下可穿透 rps 限流），配
`test_rate_limit_concurrency.py` 用固定时钟 + barrier 复现竞态。
复核：r3 `llm.delta` 批行压缩、`stream_ttl_seconds` 的 Redis `EXPIRE`、
PG `psycopg_pool` + `FOR UPDATE SKIP LOCKED` 均已在既有代码落地，
WORKLOG 10:45 挂账的第 8–10 项不再是待办。

---

# 第四批：fan-in 一致性判定 + 精确节点级回边

## 1. fan-in 不再把矛盾「拼没了」

`fanout.py` 原先把各路文本按路标拼成 `joined_text`。多路结论互相打架时，
用户看到的是一段看起来很一致的长文——矛盾被拼接动作悄悄抹平。新增
`apps/api/fanin.py` 在汇总阶段做可解释的一致性检查：

- **立场抽取**：优先 JSON 的 `conclusion` / `verdict` / `claim` 等显式字段，
  其次「结论：」行，最后回退第一句；失败路、空文本、单字结论不参与。
- **两类显式矛盾**：`polarity`（同一命题被肯定又否定）、`numeric`
  （显式结论里同一指标数值相对差 > 25%）。自由文本里的编号不参与数值判定，
  避免 `agent0:任务0` 被误判成「两个测量结果」。可比结论少于 2 路 → `insufficient`。
- **不静默择一**：冲突一律 `resolution=unresolved`，`joined_text` 顶部显式标注，
  `hint` 指向第三方证据或人工裁决；`ok` 的语义保持不变（只表示各路调用是否成功）。
- **留痕**：复用冻结类型 `audit.recorded`（node=`a3.fanout.conflict`），
  `event_key` 由冲突内容派生，重复汇总不重复留痕；`joined` 帧 payload 带
  `conflicts` / `consensus_detail`，事件类型零新增。
- **中文坑**：「无效」= 无+效，肯定侧却是「有效」= 有+效。只剥否定词会得到
  「效」vs「有效」，命题键对不上。改为剥离「极性标记词」（否定 + 对应肯定侧
  `有/已/是/会/能` + 英文系动词/冠词），两侧才落在同一键上。
- 检测是**确定性字符串规范化、不接模型**，只覆盖显式矛盾，对外一律称「疑似分歧」，
  不承诺语义裁决。前端 `FanoutPanel` 加「未自动择一」警示卡片与对齐/证据不足提示。

## 2. 回边从「整趟重跑」改成节点级

`_maybe_replan` 原来是整趟 DAG 重跑，连 `search` / `read` 都会再打一遍外部源。
本批按 TaskKind 切开：

- `REPLAN_REUSE_KINDS = {plan, search, read, extend, memory}`：结果已留在
  `RunContext`（evidence / citations / memories），重跑只会重复打外部源或重复写库。
- 只重做推导链 `verify / compute / write / cite / arbitrate / review`——
  触发回边的正是 verify 大面积驳回，而 `_reset_for_replan` 清掉的正是
  claims / verdicts / 派生产物，切分语义一致。
- **闭包传播**：任何依赖重做节点的任务必须一起重做（含复用类）。否则它会拿着
  上一轮旧推导结果，却挂在新的上游后面——这是最隐蔽的不一致。
- `graph.py`：`topo_order(..., external=...)` 允许依赖指向「上一轮已完成」的节点；
  `TaskGraph(..., external_done=...)` 让复用节点不进执行队列但被视为已满足依赖，
  Dispatcher 不会误判。空图 / 全复用类 → 退回整趟重跑，旧行为不退化。
- `a9.replan` 事件带 `scope`（mode / rerun_count / kept_count / kinds），
  取消检查、迭代上限、HITL 闸门保持不变。
- **前端可见**：`EventTimeline` 的 `stage.changed` 行读 `payload.scope`，
  渲染「复用 N 个（kinds）」「重做 M 个（kinds）」两枚徽章，`mode=full` 时标注
  「无可复用节点，整趟重跑」；`a9.replan` 用琥珀色与常规阶段流区分（返工要显眼）。
  同时补齐 `NODE_LABELS`：`a9.extend/memory/memory.write/arbitrate/cite/replan/cancel`、
  `a3.fanout/conflict`、`demo.cancel`，`run.finished` 的 `status` 不再直出英文。

## 3. 复核结论

- 全量 `616 passed / 127.77s`；新增 `test_fanin.py` 28 条、`test_replan_scope.py` 14 条。
- 前端 `CI=false npm run build` → `Compiled successfully.`，`main.b98dc2ce.js 81.17 kB (+439 B)`。
- 剩余开放项：计算沙箱（用户明确暂缓）、A2A push notification / 角色间消息 /
  MCP resources（协议扩展，未排期）。

## 第四批：工作空间（按课题隔离）

### 1. 为什么是「虚拟默认空间」

`workspace_id = ""` 表示默认空间，**不落 `workspaces` 表**。这样：

- 升级前的 `runs` / `files` 一行不改就归位（列默认值就是空串），不需要数据迁移脚本；
- 记忆的 `ns_id` 对默认空间仍等于 `tenant_id`，存量记忆与既有调用方语义完全不变；
- 少一张表的默认行，就少一处「删除/改名/权限」的特殊分支。

自建空间才落表，id 形如 `ws_<16hex>`。

### 2. 改了什么

| 层 | 改动 |
|---|---|
| schema | 新增 `workspaces` 表（含 `uq_workspaces_name` 防同租户重名）；`runs` / `files` 加 `workspace_id` |
| 迁移 | 新增 `apply_column_migrations`：老库用 `ALTER TABLE` 补列（SQLite 查 `PRAGMA table_info`、PG 查 `information_schema`），补列后才建依赖该列的索引——顺序反了老库会直接报 `no such column` |
| 服务 | 新增 `WorkspaceService`（create/list/update/delete/ensure），跨租户一律按「不存在」处理，不泄露他人空间 |
| run | `RunService.create` 接收并校验 `workspace_id`，写列 + 写进 `state_json`；新增 `list_runs`（`None`=不过滤、`''`=默认空间） |
| 文件 | `create_file` / `list_files` 带 `workspace_id`；`FileInfo` 必须同步加字段，否则 `FileInfo(**row)` 会因多一列直接 TypeError |
| 记忆 | `memory_bridge` 写入改用 `workspace_ns_id`；`_load_memories` 只过滤 `namespace='project'` 的条目——`user`/`thread` 空间本来就该跨课题通用 |
| 前端 | 新增 `WorkspaceSwitcher`（切换/新建/删除）；侧栏顶部常驻切换器；「科研项目」面板改名为「工作空间」并重写文案（原来写的「科研项目即已创建的研究运行」正是缺这层的根源）；`RunMeta` 带 `workspace_id` 并按空间过滤；建 run / 传文件 / 重跑都带空间归属 |

### 3. 删除语义

有数据的空间删除默认 409（并给出 `runs`/`files` 计数），`force=true` 才执行，
且执行的是**迁回默认空间**而不是级联删除：`runs.workspace_id`/`files.workspace_id` 置空、
`project` 命名空间记忆的 `ns_id` 迁回默认 ns，然后删空间行。

### 4. 验证

- 全量 `634 passed / 144.08s`（+18：`test_workspaces.py`），零回归。
- 新用例覆盖：默认空间虚拟性、重名 409、跨租户不可见/不可用、run/文件/记忆三类过滤、
  存量行归默认空间、有数据删除 409 与 force 迁移、老库自动补列且幂等。
- 前端 `main.2296f634.js 83.75 kB`。

## 第五批：语义校验改为基于原文（不再自我评价）

### 1. 原来的问题：校验是「模型给自己打分」

`read` 已经在用正文（`_attach_fulltext` 抓 PDF，前 6000 字喂给模型），但 `verify`
拿到的是 `claim["support"]`——**read 阶段模型自己写的那句话**，再让模型判断
「这句支持那条论断吗」。顺着自己的措辞当然能判 supported，等于没校验。

### 2. 改法

| 环节 | 改动 |
|---|---|
| read | 抓到的正文回写到 `ctx.evidence[i]["fulltext"]`（上限 18000 字）；claim 记 `evidence_index` 指回证据池，不复制正文副本 |
| verify 取依据 | 新增 `_claim_evidence`：优先正文 → 摘要 → claim 自述（`claim_support`）→ 无（`none`）。没有 `evidence_index` 的旧 claim 按 DOI/标题在证据池里认领同一篇 |
| 段落定位 | `_best_excerpt` 按论断与原文的词面重叠挑相关段落（含前后各一块，保留限定条件），单条预算 1400 字。不用整篇：token 撑不住，且整篇越长模型越容易顺着结论编依据 |
| 引文核验 | prompt 要求 supported 必须给 `quote`（原文原话，不得改写）；`_quote_in_source` 去标点后比对，**引文对不上就降级** |
| 降级规则 | supported 但无可核验引文 → `partial` + `downgraded`；模型漏答 → `partial` + `missing`（不计入驳回）；模型调用失败 → `unverified`；无任何依据 → `unverified`（`basis=none`），压根不调模型 |
| 诚实性字段 | 每条 verdict 带 `basis`（fulltext / abstract / claim_support / none）与 `quote_verified`；节点 data 带 `basis_counts` / `quote_verified` / `downgraded` 统计 |
| write | digest 里每条结论标「依据：正文原文 / 仅摘要 / 上阶段自述」，措辞随之收放（仅摘要须写「摘要报告了…」）；「局限」由 `_evidence_basis_note` 按实际依据生成，不再写死那句已经不成立的「本稿未接入全文解析与语义蕴含校验」 |

### 3. 为什么坚持「引文对不上就降级」

模型能编一句听起来很像论文的话，但它编的话不会出现在我们抓到的正文里。
这是「不编造」唯一可自动执行的一道闸——只靠 prompt 要求「不要编」是不够的。

代价是会有误伤：模型意译、跨语言引用、原文被 18000 字截断时都可能核验不上。
所以降级只降到 `partial`（仍可写进正文但须标强度有限），不是直接判 unsupported；
同时 `downgraded` 单独计数，能看出是「校验变严了」还是「模型在瞎编」。

### 4. 验证

- 全量 `642 passed / 177.86s`（+8：`test_verify_to_write.py` 新增 `SemanticVerifyOnSourceTest`）。
- 新增用例：正文依据进 prompt（而非 support）、编造引文降级、模型漏答不计驳回、
  无依据不调模型、段落定位命中相关块、引文核验容忍标点、局限措辞随依据变化。
- **真机（本地 qwen3:8B + 真实正文）`SEMANTIC_VERIFY=PASS`**：
  正文支持的论断 → `supported` + 引文可核验；
  原文没有的「1280 名受试者」→ `unsupported`（理由：片段未提及受试者数量）；
  与原文矛盾的「未封装 1000 小时后 91%」→ `contradicted`（理由：原文写的是降至 8% 以下）。

---

# 复核（2026-11-10 12:56）：历史条目与当前能力对照

本文件按批次累积，早前条目是**当时的真实状态**，不是当前结论。集中说明以免误读：

| 早前条目 | 当前状态 |
|---|---|
| 第二批「读全文 未做，仍只到摘要」（§246） | 已做：`orchestration/fulltext.py` 尽力抓 PDF 正文，回写 `evidence.fulltext`（上限 18000 字），抓不到退回摘要并在 `basis` 留痕 |
| 第二批「fan-in 语义冲突合并未做」（§336） | 已做：`apps/api/fanin.py` 检 polarity / numeric 两类显式矛盾，一律 `unresolved`，不静默择一 |
| 第二批「质量评测需人工标注集」（§335） | 第一档离线自洽性评测已落地（`eval/run_eval.py` + `test_eval_checks.py`）；研究质量指标仍未做 |
| 第三批「回边是整趟重跑」（§237） | 已升级为节点级回边（§413）：证据类节点复用，只重做推导链，沿 `depends_on` 传播闭包 |
| A2A「tasks/cancel 只标记不抢占」 | 已做协作式取消，`runs.status='cancelled'` 为唯一真相源 |

本轮还修掉一个假接口：`GET /v1/tools/keywords/status` 原先无条件返回 `healthy`
（代码里留有 TODO），现改为真探测 tfidf、对 keybert 只检查依赖是否安装（不加载模型，
避免健康检查触发下载 / 外网），核心方法不可用时返回 `unavailable` 并附原因。
新增 2 条防回归测试，验证「依赖缺失时不得谎报 healthy」与「探测范围如实标注」。
验证命令：`SCILOOP_ENV=ci python -m pytest apps/api/tests/test_keywords.py -q` → `12 passed`。
