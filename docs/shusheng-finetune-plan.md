# 书生大模型适配与参数微调方案（SciAgent / A3 平台）

> 状态：**规划文档，未落地任何代码**。本文只给计划与方法，不含已实现声明。
> 编写日期：2026-11-10。适用工作区：`sciagent`。

---

## 0. 结论先行

1. **先别急着训练。** 平台当前所有模型问题里，有相当一部分属于「接入规格」而非「模型能力」：
   JSON 输出形状、TaskKind 枚举、思维链吞 token、长上下文截断。这些靠 prompt / few-shot /
   解码参数就能解决，成本为零。P0 阶段必须先把基线测出来，再决定要不要动权重。
2. **双轨推进，以可复现的自训为主线。**
   - 路线 A：云端平台托管 SFT（上传数据 → 拿新 model id → 改配置）。最快，但权重通常不可导出。
   - 路线 B：开源书生系权重（InternLM3-8B-Instruct 等）+ XTuner QLoRA/LoRA，
     云端 GPU 训练，LMDeploy 起 OpenAI 兼容服务。可复现、可回滚、可离线。
3. **本项目最大的优势是训练数据不用人工标注。** 平台里已经有可自动判分的信号：
   `_normalize_decomposition`（JSON / kind 合法性）、`_quote_in_source`（引文可核验）、
   `quote_verified` / `downgraded` / `missing`、`last_mode=offline`（拆解回落）。
   这些既是标签，也是 DPO 的 chosen/rejected 对。
4. **上线门禁必须是三层的**：通用能力不退化 + 平台格式合规率 + 端到端回归。
   只测「训练 loss 降了」就上线，是这个项目最容易踩的坑。

---

## 1. 先厘清「书生」指哪一个

代码库里同时存在三条同名线索，必须先确认你手上云端平台属于哪一类，否则方案会走错：

| 线索 | 代码证据 | 性质 |
| --- | --- | --- |
| 书生 / 端砚 API | `vendor/supervisor.py` 的 `intern_client`、`docs/WORKLOG.md` 里的 `discovery-api.intern-ai.org.cn`、`intern-s2` | A9 编排引擎假设的 SDK，本仓库未安装，已用 shim 绕开 |
| 商汤日日新 / 书生 | `SettingsDialog.tsx` 预设 `https://api.sensenova.cn/compatible-mode/v1` + `SenseChat-5`；`llm.py` 的 `SHUSHENG_API_KEY` | 闭源云端推理 API，商汤 SenseCore MaaS 对外提供「自定义模型训练 / 模型微调」能力 |
| 书生·浦语 InternLM | 上海 AI Lab 开源权重，如 `internlm/internlm3-8b-instruct`（8B，Apache-2.0，32K 上下文） | 可下载权重，可真正做参数微调 |

**自检三问**（决定走 A 还是 B）：

- 平台是否允许下载基座权重？→ 允许 → 可走 B。
- 平台是否提供 SFT / 微调接口（而不只是 `chat/completions`）？→ 提供 → 可走 A。
- 是否只有 GPU 算力、没有托管训练服务？→ 直接走 B。

> 若平台只提供推理 API 且不开放训练，那么「参数微调」在平台上无法完成，
> 唯一可行路径是 B：把开源权重拉到你自己的云端 GPU 上训练。

---

## 2. 平台现状盘点（微调要对齐的契约）

全部模型调用收敛在一个文件：`apps/api/services/llm.py` 的 `LLMClient`（纯标准库，
OpenAI 兼容 `chat/completions`）。配置三件套 `base_url / model / api_key` 必须**整组同源**，
否则会出现 `mixed` → 401（历史上真实踩过）。

| # | 调用点 | 输出契约 | 关键约束 |
| --- | --- | --- | --- |
| T1 | `orchestration/decompose.py` 的 `LLMSupervisor` | `{"tasks":[{kind,title,description,depends_on,index}]}` | 固定 10 种 TaskKind；`depends_on` 为 0 基索引；2~12 个任务；非法即回落离线模板 |
| T2 | `orchestration/nodes.py` 的 `verify` | JSON 数组 `[{claim_id,verdict,reason,quote}]` | `verdict` ∈ supported/partial/unsupported/contradicted；`supported` 必须给能落到原文的 `quote` |
| T3 | `orchestration/nodes.py` 的 `write` | 300-500 字中文，三小节 | 只有 supported 可写成确定结论；仅摘要级依据须用「摘要报告了…」限定语气；数字只能引用给定统计 |
| T4 | `orchestration/actions.py`、`services/followup.py` | 自由文本 | 长文 2000 token / 180s 超时；追问 1200 token |

其他硬约束：

- `temperature` 全局固定 **0.3**，`_build_body` 里写死；评测时必须用同一参数，否则不可比。
- `no_thinking`：`chat_template_kwargs.enable_thinking=false`，防止重推理模型把 `max_tokens`
  全烧在思维链上返回 `content=""`；服务端不认该字段会 400，客户端已内置自动去字段重试。
- **长度陷阱**：`read` 节点把正文回写 `ctx.evidence[i]["fulltext"]`，上限 **18000 字**；
  `verify` 的 `_best_excerpt` 按 1400 字预算取片段，再拼论断清单 + 研究目标。
  实际 prompt 常在 2k~6k token。**训练时若用 2048 截断，模型会学到「长上下文就省略」，
  正好摧毁刚做完的语义校验能力**。这是本方案里最需要注意的一条参数。

---

## 3. 两条技术路线

### 路线 A：云端平台托管 SFT

适用：书生 / 商汤 SenseCore MaaS 提供模型微调服务，且允许上传训练数据。

流程：准备 JSONL（平台规定格式，通常为 `{"messages":[{"role":"system"...},...]}`）
→ 控制台创建微调任务，选基模、填超参 → 训练 → 拿到新的 model id / 独立 endpoint
→ 只改配置即可接入。

优点：零 GPU 运维、最快出结果、推理服务现成。
代价：**通常拿不到权重**；超参受平台限制；训练数据出域与留存条款需要确认；形成平台锁定。
接入改动：`data/config.json` 的 `llm.model`（若给了独立 endpoint 则同时改 `llm.base_url`），
`SettingsDialog.tsx` 增一条预设。**不改任何编排逻辑**。

### 路线 B：开源权重自训（推荐主线）

适用：有云端 GPU 算力，需要可复现、可回滚、可离线部署。

工具链（均为官方生态，Apache-2.0）：

- 训练：**XTuner**，`pip install -U 'xtuner[deepspeed]'`。
  注意 XTuner 目前存在两套入口：经典 CLI `xtuner train <config>`（0.1.x，适合 8B LoRA/QLoRA）
  与 v1 的 `xtuner/v1/train/cli/sft.py`（面向超大 MoE / 多模态）。
  **8B 级微调请锁定经典 CLI，不要混用两套配置格式。**
- 部署：**LMDeploy**，`lmdeploy serve api_server <path> --model-name <name> --server-port 23333`，
  直接给出 OpenAI 兼容 `/v1/chat/completions`。
- 评测：**OpenCompass**（通用能力不退化）+ 平台自建回归（格式合规率 + 端到端）。

接入改动：`llm.base_url` 指向自建服务 `http://<host>:23333/v1`，`llm.model` 填
`--model-name` 的名字；其余代码零改动。若自建服务不认 `chat_template_kwargs`，
现有的 400 自动降级逻辑会兜住。

> 建议：A 做「快速验证」与对照，B 做「正式资产」。两条线用同一份评测集，
> 谁过门禁谁上线；避免单平台绑定。

---

## 4. 训练数据：从平台信号自动生成（核心方法）

### 4.1 先加一个可关闭的采样钩子（P0 唯一需要的代码改动）

平台目前没有把完整的 `(system, user, assistant)` 持久化，事件流里只有片段。
在 `services/llm.py::LLMClient.chat()` 里增加一个默认关闭的旁路：

- 开关 `SCILOOP_LLM_CAPTURE=1` 才写；默认 0，生产零影响。
- 落盘到 `data_dir()/finetune_samples/<date>.jsonl`，字段：
  `call_site`（T1/T2/T3/T4）、`messages`、`response`、`max_tokens`、`auto_score`。
- **红线**：绝不写 `api_key`；请求头不落盘；用户研究文本按需要可做哈希或本地脱敏；
  与 `public_view()` 的掩码规则保持一致。
- 采样率可配（如 20%），避免撑爆磁盘。

### 4.2 自动判分：直接复用已有函数，不人工标注

| 信号来源 | 判分函数 / 字段 | 产出标签 |
| --- | --- | --- |
| `decompose.py::_normalize_decomposition`、`_ALLOWED_KINDS` | JSON 可解析、kind 合法、任务数、depends_on 无环 | T1 正样本 / 负样本 |
| `nodes.py::_quote_in_source` | `quote` 是否落在给定原文 | `quote_verified` |
| verdicts 的 `downgraded` / `missing` / `mode` | supported 但引文造假、漏答、元数据-only | 负样本、DPO rejected |
| `LLMSupervisor.last_mode == "offline"`、`a9.supervisor` 事件的 `decompose_error` | 模型拆解失败回落 | 失败样本（最有价值） |
| `TaskGraph` / `topo_order` | 依赖闭包合法、无环 | DAG 合法性 |

**四类样本子集**（建议起步规模）：

| 子集 | 内容 | 起步条数 | 判分方式 |
| --- | --- | --- | --- |
| T1 DAG 拆解 | brief → `{"tasks":[...]}` | 600~1000 | 规则 100% 自动 |
| T2 论断核验 | 目标 + 原文片段 + 论断清单 → verdict JSON + quote | 800~1500 | 规则 + 金标抽检 |
| T3 综述写作 | digest（按依据级别分组）→ 三小节正文 | 300~600 | 金标人工抽检 10% |
| T4 追问/长文 | 问答对 | 300~500 | 人工抽检 |

合计 **2k~5k 条**起步即可看到格式合规率的明显变化；不要一上来追求十万条。

### 4.3 必须包含的边界样本（决定「诚实性」是否守住）

- `downgraded=True`：模型答了 `supported` 但 `quote` 对不上原文 → 正确输出应是 `partial`。
- `missing`：模型漏答某条 claim → 正确输出应覆盖所有 `claim_id`。
- `unverified` / `basis=none`：没有原文时不得编造结论。
- `basis=abstract`：措辞必须是「摘要报告了…」，不能写成确定结论。
- `mode=metadata_only`：不得冒充语义校验。
- T1 的「顶层数组 / 自定义 kind / 1 基 depends_on / JSON 被截断」→ 正确输出仍是规范 JSON。

### 4.4 数据格式转换

XTuner 经典格式：

```json
{"conversation":[{"system":"...","input":"...","output":"..."}]}
```

平台托管 SFT 一般是 JSONL `{"messages":[{"role":"system","content":"..."}, ...]}`。
写一个 `scripts/export_finetune.py` 做单一数据源 → 两种格式导出，避免两份数据漂移。

划分：train / eval = 9:1，**按 run_id 分组切分**（同一 run 的多轮调用不能既在训练又在评测，
否则泄漏会让指标虚高）。去重按 `messages` 哈希；剔除含密钥、邮箱、机构隐私的样本。

---

## 5. 参数与训练配置（可直接使用的一组起始值）

### 5.1 方法阶梯

| 阶段 | 方法 | 何时升级 |
| --- | --- | --- |
| 首轮 | QLoRA（4bit NF4 + 双重量化） | 默认，2k~5k 条数据足够 |
| 二轮 | LoRA（bf16，r=64） | 格式问题已解决、需要改写作风格/语气时 |
| 三轮 | DPO 偏好优化 | 有稳定 chosen/rejected 对之后（见 §9） |
| 不建议 | 全参微调 | 数据量 < 50k 时极易灾难性遗忘；且平台语义校验的兜底逻辑会被绕过 |

### 5.2 超参表

| 参数 | 首轮 QLoRA | 二轮 LoRA | 说明 |
| --- | --- | --- | --- |
| 基座 | InternLM3-8B-Instruct | 同 | Apache-2.0，32K 上下文，`transformers>=4.48` |
| `lora_r` / `lora_alpha` / `dropout` | 16 / 32 / 0.05 | 64 / 128 / 0.05 | 小数据用大 r 反而过拟合 |
| `target_modules` | q,k,v,o,gate,up,down | 同 | 覆盖全部线性层 |
| `learning_rate` | 1e-4（范围 1e-4~2e-4） | 5e-5 | QLoRA 可比全参高一个量级 |
| scheduler | cosine + warmup 3% | 同 | |
| `max_epochs` | 2~3 | 2 | 小数据超过 3 epoch 明显过拟合 |
| per_device_batch × accum | 2 × 8 = 16 | 2 × 16 = 32 | 有效 batch 16~32 |
| **`max_length`** | **4096 底线，推荐 8192** | 8192 | 见 §2 长度陷阱，不能用 2048 |
| 精度 / 显存优化 | bf16 + gradient_checkpointing | 同 | DeepSpeed ZeRO-2（多卡 ZeRO-3） |
| grad clip / weight decay | 1.0 / 0.0~0.01 | 同 | |
| `temperature`（推理评测） | 0.3 | 0.3 | 与平台固定值一致，否则不可比 |

### 5.3 资源对照（8B 模型，估算）

| 配置 | 显存 | 卡数 | 备注 |
| --- | --- | --- | --- |
| QLoRA 4bit | ~16-24 GB | 1×24GB | 单卡即可首轮验证 |
| LoRA bf16 | ~40-80 GB | 1~2×80GB | 开源权重 8B bf16 约 17.6 GB |
| 全参 + ZeRO-3 | 数百 GB | 8×80GB | 本阶段不推荐 |

若平台只给推理 API 无 GPU，则路线 A 是唯一选择，超参以平台控制台可填项为准，
把上表当作对照基线（尤其 `max_length` 与 epoch 数）。

### 5.4 命令骨架（示意，按平台实际文档调整路径）

```bash
conda create -n xtuner python=3.10 -y && conda activate xtuner
pip install -U 'xtuner[deepspeed]'

xtuner list-cfg -p internlm3          # 若无预设，取最接近的 internlm2_5 配置再改基座路径
xtuner copy-cfg <cfg_name> ./configs/
# 编辑 configs/...py：改 model path、data 路径、max_length、lora_r/alpha、lr、epochs

NPROC_PER_NODE=1 xtuner train ./configs/internlm3_8b_qlora.py --deepspeed deepspeed_zero2
xtuner convert pth_to_hf ./configs/internlm3_8b_qlora.py \
  ./work_dirs/.../epoch_3.pth ./output/adapter
xtuner convert merge <base_model> ./output/adapter ./output/merged --max-shard-size 2GB

lmdeploy serve api_server ./output/merged --model-name shusheng-sciagent \
  --server-port 23333
```

> 若走 XTuner v1 入口（`xtuner/v1/train/cli/sft.py`），配置结构与上面完全不同，
> 不要复制经典 CLI 的 `copy-cfg` 配置过去。

---

## 6. 评测门禁（不通过不换模型）

评测集必须是**微调前后同一套**、同一 `temperature=0.3`、同一 `max_tokens`。

**第 1 层：通用能力不退化（防灾难性遗忘）**
OpenCompass 抽样 CMMLU / MMLU / IFEval / GPQA-Diamond / MATH-500，
相对基座下降 **> 2 个百分点即回滚**。小数据微调最容易在这里翻车。

**第 2 层：平台格式合规率（真正的目标）**

| 指标 | 门禁 |
| --- | --- |
| T1 输出 JSON 一次可解析率 | ≥ 98% |
| T1 TaskKind 合法率 / depends_on 无环 | ≥ 99% / 100% |
| 拆解回落离线模板率 | 不高于基线，且 ≤ 2% |
| T2 覆盖全部 `claim_id`（漏答率） | 0 |
| T2 `quote` 可核验率 | ≥ 95% |
| T2 verdict 与金标一致率 | ≥ 90% |
| T3 仅摘要级依据误写成确定结论 | 0（硬红线） |

**第 3 层：端到端回归**

- `cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests -q` → 当前基线 **642 passed**，全绿。
- `_smoke_verify/verify_semantic.py` → `SEMANTIC_VERIFY=PASS`（3/3 判定正确）。
- `_smoke_verify/verify_exe.py` → `EXE_VERIFY=PASS`（含前后端契约断言）。
- 延迟 / 成本：p95 不高于基线的 1.2 倍。

**上线方式**：配置层灰度。`config.json` 里三件套整组切换，保留旧模型配置；
出问题直接切回（平台已有 `downgraded` / `unverified` / 离线模板兜底，风险可控）。

---

## 7. 接入改动清单（改动面很小）

| 文件 | 改动 | 必要性 |
| --- | --- | --- |
| `apps/api/services/llm.py` | 采样钩子（默认关）、可选模型预设常量 | P0 需要 |
| `scripts/export_finetune.py`（新增） | 单一数据源导出 XTuner / 平台两种格式 | 需要 |
| `apps/web/src/components/SettingsDialog.tsx` | 增「书生微调模型」预设项 | 路线 A 需要 |
| `data/config.json` / `SCILOOP_LLM_*` | 三件套整组切换 | 上线时 |
| `_smoke_verify/*` | 增微调模型的契约断言（若前端新增文案） | 防回归 |

**明确不需要改**：`orchestration/` 的 DAG、`nodes.py` 的校验逻辑、事件类型表。
微调只换底座，不改行为契约——否则前面 642 条测试与语义校验的意义就没了。
红线：冻结事件表零新增类型，沿用 `node` 前缀区分。

---

## 8. 阶段计划（每阶段有产出物与验收）

| 阶段 | 目标 | 产出物 | 验收标准 |
| --- | --- | --- | --- |
| **P0 基线与规格冻结** | 确认是否真需要微调 | 4 类调用的 prompt/输出 schema 契约文档；基线失败率报告；采样钩子 | 采集 ≥ 500 条真实调用；测出 T1 回落率、T2 引文核验率、T3 依据措辞违规率 |
| **P1 数据构建** | 自动标注训练/评测集 | JSONL × 2 格式、`export_finetune.py`、去重脱敏报告 | 2k~5k 条；按 run_id 分组切分；人工抽检 10% 准确率 ≥ 95% |
| **P2 首轮训练** | 跑通全链路 | QLoRA adapter、merged 权重、训练日志 | 1~2 epoch 内 loss 正常收敛；能 `xtuner chat` 对话；能起 LMDeploy 服务 |
| **P3 评测与迭代** | 过门禁 | 三层评测报告、参数对照表、必要时 DPO 偏好对 | §6 全部达标；否则调 r / lr / epoch / 数据配比重训 |
| **P4 灰度上线** | 可回滚地切换 | 新模型配置、监控看板、回滚预案 | 全量 642 passed + 两个 VERIFY=PASS；观察 1~2 周后再全量 |

**先做零训练对照**：P0 里同时跑一组「prompt + few-shot + 解码参数优化」（不加训练），
与微调版在同一评测集上比较。若纯 prompt 就能达标，直接省掉训练成本。

---

## 9. 进阶：DPO 偏好对（本项目独有的低成本收益）

平台已经天然产生偏好信号，无需人工打分：

| chosen | rejected |
| --- | --- |
| `verdict=supported` 且 `quote_verified=True` | `downgraded=True`（supported 但引文造假） |
| 覆盖全部 `claim_id` 的完整 JSON | `missing`（漏答）或被截断的半截 JSON |
| `last_mode="llm"` 的规范 DAG | `last_mode="offline"` 的回落输入对应输出 |
| `basis=abstract` 时用「摘要报告了…」 | 同一输入却写成确定结论 |

用 XTuner 的 DPO / ORPO 配置做一轮轻量偏好优化（数据量可小到几百对），
专门压「冒充校验」这类行为。这一步的收益往往比继续堆 SFT 数据更高。

---

## 10. 红线与风险清单

1. **配置三件套整组同源**：`base_url / model / api_key` 混搭会 401，换模型时最容易犯。
2. **`max_length` 不能 2048**：会学到长上下文截断，直接破坏语义校验（§2）。
3. **推理参数对齐**：`temperature=0.3` 固定，训练后评测不可改，否则指标不可比。
4. **思维链吞 token**：若改用思考版基座，必须验证 `no_thinking`；自建 LMDeploy
   不认 `chat_template_kwargs` 时会 400，现有自动降级可兜住但要实测。
5. **api_key 永不落训练数据 / 日志 / 审计**：沿用 `public_view()` 掩码规则；
   采样钩子默认关闭、可配采样率、脱敏后再导出。
6. **数据出域**：走路线 A 前确认平台对训练数据的留存、复用、删除条款（用户科研数据）。
7. **平台锁定**：托管 SFT 产出的模型通常只能在平台内调用，权重不可导出 → 必须保留 B 作为备份。
8. **授权**：InternLM3 系列 Apache-2.0，商用友好；闭源平台模型按服务条款使用，逐条核对。
9. **事件类型冻结表零新增**；若改前端预设文案，注意 CRA 构建会把中文转成 `\uXXXX`，
   EXE 验证要搜转义串而非字面中文。
10. **不要绕过兜底逻辑**：微调后 `downgraded` / `unverified` / 离线模板仍必须生效，
    不能因为「模型变强了」就删掉校验代码。

---

## 11. 需要拍板的两件事（已给默认值，不阻塞执行）

1. **云端平台属于哪一类**（只推理 / 提供托管 SFT / 提供 GPU 算力）。
   *默认按「既有 GPU 算力又有托管 SFT」规划* → B 为主线、A 为快速对照。
   若实际只有推理 API，请把 P2 改写为平台控制台建任务，其余阶段不变。
2. **优化目标优先级**（结构化合规率 / 中文综述质量 / 延迟成本）。
   *默认「结构化合规率优先」*：它直接决定 DAG 能否跑通、语义校验能否成立；
   写作质量与成本放在 P3 迭代里处理。

> 本方案刻意不承诺「训练后一定变好」。所有结论以 §6 门禁为准，不达标就回滚到
> 纯 prompt 方案，平台现有兜底逻辑保证功能不中断。
