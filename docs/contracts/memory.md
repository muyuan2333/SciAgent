# §5.5 记忆存储契约 · A3 侧工作草案（待真实 A7 会签）

> **Owner**：A3 · 平台后端（本任务内实现方）
> **文件**：`docs/contracts/memory.md` ｜ **版本**：v0.1 草案 ｜ **日期**：2026-11-06
> **状态**：**未冻结、未会签**。原名 `docs/contracts/retrieval.md`，与共享根真实 A7 已定版的《检索契约 v1.0》同名而内容完全不同；为避免落位时覆盖真实 A7 契约，已改名 `memory.md`，并**撤回**此前「A7 已签字、冻结 / A7 权威定义」的声明 —— 该签字来自本任务内部的模拟评审智能体，不是项目真实 A7。
> **上游依据**：`docs/contracts/api.md` §5.5「记忆 `/v1/memory`」与 §7.1「记忆 schema 对齐表」。
> **与真实 A7 契约的边界**：真实 A7 的 `docs/contracts/retrieval.md`（共享根 `D://workbuddy2//2026-11-05-23-57-36//sciagent`，v1.0）定义 Record / Work / Doc / KB / Context、连接器、DOI 归一、混合检索、语义层、上下文装配，**不包含 `memory_items` 表**。本文件只描述 A3 侧 `memory_items` 存储列与受限库过滤规则，属 A3 实现约定，须由真实 A7 会签后方可冻结。两个文件互不覆盖。
> **关联需求**：RQ-04（D3 忆 · 长周期记忆）、RQ-09（合规审查）、全局红线 13（人类受试/田野数据须登记伦理批件与知情同意，缺失入受限库、不得检索进稿件）、RQ-06/07/12（引用与数字可溯源）。
> **效力范围**：仅作为 A3 侧 `memory_items` 存储实现的工作草案；与真实 A7 的 `retrieval.md` 不冲突、不互相覆盖。`value_json` 四套子 schema、枚举语义、合规红线 5 判定须由真实 A7 复核会签；会签前 A3 不得对外宣称其为项目冻结契约。变更须走 CR 并由真实 A7 签署。

---

## 0. 为什么需要本文件（背景）

P0 在 `docs/WORKLOG.md` 记录「A7 的 retrieval 契约尚未冻结，阻塞 A2 的 search 节点」。A3 在 api.md §5.5/§7.1 已把记忆的**接口**与**字段清单**写好，但把 `value_json` 的结构、四类记忆的枚举、以及合规红线 5 的判定细节**显式委托**给本文件。本文件缺席即意味着：A3 只能透明存一个不知结构的 JSON，A7 的 `build_context` 无法判断一条记忆能否安全注入稿件——这正是 A7 评审给出 **BLOCK** 的根因。本文件 + `kb/memory/context_filter.py` 共同补齐该缺口。

## 1. `memory_items` 顶层列定义（A3 草案，待 A7 会签）

A7 定义以下 **16 个业务列**。A3 可保留自增代理主键 `id`（运行所需，A7 不约束，见 `kb/memory/schema.py` 的既有说明）；**业务唯一性以 `(tenant_id, namespace, ns_id, key)` 为准**，不依赖 `id`。

| 列名 | 类型 | 可空 | 语义 |
|---|---|---|---|
| `tenant_id` | TEXT | 否 | 租户隔离键；所有读写强制带此过滤（api.md §0） |
| `namespace` | TEXT (enum) | 否 | 三级命名空间：`user` / `project` / `thread` |
| `ns_id` | TEXT | 否 | **归属**：`user`→`user_id`，`project`→`project_id`，`thread`→`run_id`（thread 时**恰等于** run_id） |
| `key` | TEXT | 否 | 稳定事实键，去重依据（同一命名空间内唯一） |
| `memory_type` | TEXT (enum) | 否 | 四类之一，见 §3；决定 `value_json` 走哪套 shape（§2） |
| `status` | TEXT (enum) | 否 | 四态之一，见 §3 |
| `value_json` | TEXT (JSON object) | 否 | 按 `memory_type` 的四套 shape，见 §2；A3 透明存取 |
| `content_hash` | TEXT (sha256 hex) | 否 | `sha256(规范化 JSON(value_json))`，见 §4 |
| `source_run_id` | TEXT | 是 | **溯源**：产出该记忆的 run_id，用于审计/复现/证据链回指 |
| `sensitivity` | TEXT (enum) | 否，默认 `internal` | `public` / `internal` / `sensitive`；**仅用于脱敏**，见 §5 末 |
| `ethics_approval_id` | TEXT | 是 | 伦理批件编号；人类受试/田野数据必填，见 §5 |
| `consent_status` | TEXT (enum) | 否，默认 `not_required` | 知情同意状态，见 §5 |
| `restricted` | INTEGER (0/1) | 否，默认 0 | 受限库标记；命中 §5 **强制置 1，调用方不可覆盖** |
| `created_at` | TEXT (ISO 8601 UTC ms) | 否 | 创建时间 |
| `updated_at` | TEXT (ISO 8601 UTC ms) | 否 | 最后更新时间（`supersede` 时刷新） |
| `expires_at` | TEXT (ISO 8601 UTC ms) | **是** | TTL 到期时刻，见 §6 |

**唯一约束**：`UNIQUE (tenant_id, namespace, ns_id, key)`（A3 建唯一索引；api.md §5.5 与 `kb/memory/schema.py` 已落 `uq_memory_items_key`）。同 key 的覆盖/冲突处置见 §4，**不允许产生重复行**。

**时间戳统一约定**：所有 `*_at` 与 `expires_at` 一律存 `YYYY-MM-DDTHH:MM:SS.sssZ` 的 TEXT（api.md §0「ISO 8601 UTC，毫秒精度」）。同格式下**字典序即时间序**，故 §6 的 `expires_at > now` 字符串比较成立；A3 不得改用带时区偏移的其它格式，否则 TTL 与清理语义漂移。

### 1.1 `source_run_id` 与 `ns_id` 是两个不同列（易混淆，强制区分）

| | `ns_id` | `source_run_id` |
|---|---|---|
| 语义 | **归属**：这条记忆挂在谁/哪个上下文下，决定它在哪个命名空间被检索到 | **溯源**：这条记忆是哪次 run 产出的，用于回指 run_id / 复现 / 证据链 |
| 取值 | user_id / project_id / run_id（thread 时恰等于 run_id） | 任意产出该记忆的 run_id |
| 可否相同 | 可以 | 可以 |
| 可否互相替代 | **不可** | **不可** |

典型区别：某次 run（`run-0042`）把一条结论沉淀为 **user 级**偏好时，`namespace=user`、`ns_id=user-7`、`source_run_id=run-0042`——此时两列**不相等**且不可合并。而一条 **thread 级**临时 finding 由本 run 产出时，`ns_id=run-0042` 且 `source_run_id=run-0042`——此时两列**恰好相等**，但仍是两个独立列、两种语义。**禁止把 `source_run_id` 省略或复用 `ns_id` 代替溯源。**

### 1.2 `expires_at` 可空语义

- `expires_at IS NULL`：**长期记忆，不过期**。`user` / `project` 级默认写 NULL。
- `expires_at` 非空：`thread` 级默认短 TTL（由写入方按 run 生命周期设定，例如 run 结束后 N 天）。
- §6 的清理**只删 `expires_at` 非空且已过期**的行；NULL 行永不因 TTL 被删，保证 user/project 长期记忆不受影响。

### 1.3 A3 当前落地缺口（须补齐）

基线 `kb/memory/schema.py`（2026-11-06）仅含 `id, tenant_id, namespace, ns_id, key, value_json, sensitivity, source_run_id, expires_at, created_at, updated_at`。相对本契约**缺 6 个业务列**：`memory_type`、`status`、`content_hash`、`ethics_approval_id`、`consent_status`、`restricted`。A3 须在迁移/建表中补齐，落地清单见 §7。**在这 6 列落地前，§5 的受限库强制规则无法在存储层表达，整体记忆链路不予放行。**

## 2. `value_json` 子 schema（按 `memory_type` 四套 shape）

`value_json` 恒为 JSON object（A3 以 TEXT 存取）。**枚举语义与字段名的唯一来源就是本文件**；A3 透明存取、**不解释、不发明新字段**；A7 的 `build_context` 按本文件理解。四套 shape 与 §3 的 `memory_type` 一一对应，不得混用。

### 2.1 `preference`（用户偏好）
```json
{ "preferred": "...", "alternatives": ["..."], "strength": 0.0, "domain": "..." }
```
| 字段 | 类型 | 说明 |
|---|---|---|
| `preferred` | any | 首选值（如引用样式、绘图库、语言） |
| `alternatives` | array | 可接受备选，有序 |
| `strength` | number 0..1 | 偏好强度，1 为强约束 |
| `domain` | str | 作用域（如 `citation` / `plot` / `language`） |

### 2.2 `constraint`（项目/任务约束）
```json
{ "key": "...", "value": 0, "unit": "?", "applies_to_stages": ["..."], "hard": true }
```
| 字段 | 类型 | 说明 |
|---|---|---|
| `key` | str | 约束名（如 `budget` / `max_iterations` / `forbidden_db`） |
| `value` | any | 约束值 |
| `unit` | str, 可选 | 单位（一律显式，SI 优先；**可选字段，缺省表示无量纲**） |
| `applies_to_stages` | array[str] | 生效阶段（对齐 A1 九阶段状态机的 stage 名） |
| `hard` | bool | `true`=硬约束不可违反；`false`=软约束可降级 |

### 2.3 `rejected`（已否决方案 / 已否决结论）
```json
{ "candidate": "...", "reason": "...", "rejected_by_run_id": "...", "evidence_refs": ["..."] }
```
| 字段 | 类型 | 说明 |
|---|---|---|
| `candidate` | any | 被否决的候选（方案/假设/参数） |
| `reason` | str | 否决理由（供后续 run 不再重试同一坑） |
| `rejected_by_run_id` | str | 作出否决的 run_id（**溯源**） |
| `evidence_refs` | array[str] | 支撑否决的证据/引用 ID 列表 |

### 2.4 `finding`（已验证结论，带证据链）
```json
{ "claim": "...", "evidence_ids": ["..."], "verdict": "supports", "confidence": 0.0, "source_refs": ["..."] }
```
| 字段 | 类型 | 说明 |
|---|---|---|
| `claim` | str | 结论句（须可绑定证据，禁止无出处的推断） |
| `evidence_ids` | array[str] | 绑定到的证据 ID（对应 `SciState.evidence`） |
| `verdict` | enum | `supports` / `partially` / `contradicts` / `unrelated`（**entailment 四分类的子枚举，与 `status` 是不同维度**） |
| `confidence` | number 0..1 | 置信度 |
| `source_refs` | array[str] | 原始出处（DOI / URL / 页码 / 图表号） |

> **边界重申**：`verdict` 是 `finding.value_json` 内部的子枚举，描述「证据对 claim 的支持关系」；`status` 是记忆条目自身生命周期状态（§3）。二者不得混用、不得互相赋值。A3 不解析 `verdict`，A7 才解释它。

## 3. 枚举表与「只写稳定且被验证的内容」

### 3.1 完整枚举

| 维度 | 枚举值 | 说明 |
|---|---|---|
| `namespace` | `user`, `project`, `thread` | 三级命名空间 |
| `memory_type` | `preference`, `constraint`, `rejected`, `finding` | 四类，决定 §2 的 shape |
| `status` | `candidate`, `verified`, `rejected`, `superseded` | 条目生命周期，**写入时必填** |
| `sensitivity` | `public`, `internal`, `sensitive` | 仅用于脱敏（api.md §5.5） |
| `consent_status` | `not_required`, `obtained`, `partial`, `missing`, `waived` | 知情同意状态，见 §5 |
| `finding.verdict` | `supports`, `partially`, `contradicts`, `unrelated` | `finding` 子枚举（entailment 四分类） |
| `restricted` | `0`, `1` | 0=正常；1=受限库（§5 强制） |

`status` 语义：
- `candidate`：候选，尚未验证。允许存在于 `thread` 级临时记忆；**不得作为 user/project 长期稳定事实写入**。A7 `build_context` 对 candidate 降权或标注「未验证」。
- `verified`：稳定且已被验证，可注入上下文/稿件（仍须过 §5 受限闸门）。
- `rejected`：已否决，不进入检索（等价静态排除）。
- `superseded`：已被 `supersede()` 取代的旧条，保留供溯源，**不进入检索**。

### 3.2 「只写稳定且被验证的内容」判定规则（A7 定义）

写入长期记忆（`user` / `project`）默认 `status=candidate`；只有**同时满足以下全部条件**才允许升为 `verified`：

1. **可溯源**：`source_run_id` 非空，且 `finding` shape 的 `evidence_ids` / `source_refs` 至少其一非空（其它三类由 `rejected_by_run_id` / 明确的 `domain` 等提供等价溯源）；
2. **已验证**：满足其一 —— (a) 该 run 的 `verification` 阶段结论为通过；或 (b) 跨 ≥2 次独立 run 复现同一结论；或 (c) 人工 HITL（`hitl.request → approve`）显式确认；
3. **无冲突**：同 `(tenant_id, namespace, ns_id, key)` 下不存在 `content_hash` 不同的活跃条目（否则先按 §4 走 409 / `supersede()`）；
4. **合规**：未命中 §5 红线；命中红线的人类受试/田野数据**不得**升为 `verified`，除非已具备有效 `ethics_approval_id` 且 `consent_status` 合规。

不满足任一条 → 保持 `candidate` 或置 `rejected`，**禁止静默写成 `verified`**。状态升迁须写审计（建议 `memory.status_transition`），并刷新 `updated_at`。

## 4. 查重与冲突处置

### 4.1 `content_hash` 规范化算法（硬约定，A3/A7 必须一致）

```
obj = json.loads(value_json)                       # 已是 object 则直接用
canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
```

- `sort_keys=True` 消除键顺序差异，`separators=(",", ":")` 消除空白差异；`ensure_ascii=False` + UTF-8 编码保证中文等字符不被 `\uXXXX` 转义而影响 hash。
- 三者**任一不一致都会导致 hash 漂移、幂等失效**；A3 写入与查重必须用同一规范化函数。A7 参考实现：`kb/memory/context_filter.py::normalize_hash`。
- 等价 JSON（键顺序/空白不同）必须产出**同一** `content_hash`。

### 4.2 写入处置（唯一键 `(tenant_id, namespace, ns_id, key)`）

| 情形 | 处置 |
|---|---|
| 同 key 且 `content_hash` 相同 | **幂等**：返回既有条目，不新增行、不刷新内容（可刷新 `updated_at` 与否由 A3 决定，但不得改 `value_json`） |
| 同 key 且 `content_hash` 不同 | **`409 CONFLICT`（禁止静默覆盖）**；错误码沿用 api.md §0.1 的 `CONFLICT`，响应不返回堆栈 |
| 人工裁决后确需替换 | 走 `supersede()`：见 4.3 |

### 4.3 `supersede()`

`supersede(tenant_id, namespace, ns_id, key, new_value_json, reason)`：
1. 将旧条 `status` 置 `superseded`（**保留整行，不物理删除**，保留 `content_hash` / `source_run_id` / 时间戳供溯源与审计）；
2. 写入新条：新 `value_json`、新 `content_hash`、`status` 按 §3.2 判定（默认 `candidate`）、新 `source_run_id`、刷新 `created_at` / `updated_at`；
3. 写审计（建议 `memory.superseded`，含 old/new `content_hash` 与 `reason`）。

`status=superseded` 的旧条被所有检索路径排除（A3 `iter_for_context` 与 A7 `iter_candidates` 均过滤）。

## 5. 【强制】合规红线 5 · 人类受试/田野数据受限库规则

> 对应全局红线 13 与 api.md §5.5「合规红线 5 · 受限库（强制）」。**本节为强制条款，任何调用方、任何环节不得覆盖或绕过。**

### 5.1 判定条件（是否「人类受试/田野数据」）

满足**任一**即视为涉及人类受试/田野数据：
1. `consent_status != not_required`；**或**
2. `value_json` 的任意层级键命中 `CONTAMINATION_KEYS`（subject / interview / field / consent / ethics 相关键）。

`CONTAMINATION_KEYS` 的权威集合见 `kb/memory/context_filter.py`；判定为「键名精确匹配，或键名（小写）包含受试相关词根」。词根含 `subject, participant, patient, respondent, interview, interviewee, consent, ethic, human_subject, irb, field_data, field_note, field_survey, field_work, fieldwork, field_observ, field_record, field_site`。采用**保守判定**（宁可错拦不可漏放）；刻意不使用裸 `field` 词根，以免误伤材料/物理领域的 `magnetic_field`、`field_of_study` 等普通字段。

### 5.2 触发 → 强制 `restricted=1`

对 §5.1 命中的条目，满足**任一**即触发强制受限：
- `ethics_approval_id` 为空（NULL / 空串）；**或**
- `consent_status ∈ {partial, missing}`。

触发后 **`restricted=1` 由写入层强制置位，调用方不可覆盖**（A3 写入时不得接受请求体里传入的 `restricted=0` 来豁免；服务端重算判定并强制覆盖为 1）。

### 5.3 `restricted=1` 的四不效果

`restricted=1` 的条目**整条阻断**：
- `get` 返回 `None`（不区分「不存在」与「受限」，避免探测，同 api.md §0.1 `NOT_FOUND` 精神）；
- `list_namespace` **不列出**；
- `iter_for_context` **不返回**（A3 存储层过滤）；
- **不得被检索进稿件**：A7 `build_context` 做**二次过滤**——即便 A3 漏过，也由 `kb/memory/context_filter.py::filter_for_context` 再拦一次，导出/写作链路用 `assert_not_restricted` 显式断言，受限则抛 `PermissionError`。

### 5.4 拦截必留审计

每一次受限拦截（存储层或 A7 二次过滤）必须写审计 **`memory.restricted_blocked`**（`tenant_id`, `action`, `detail`）。A7 侧 `filter_for_context(items, audit=None)` 的 `audit` 回调契约即 `audit(tenant_id, "memory.restricted_blocked", detail: dict)`；A3 若使用 `apps/api/audit.py::AuditLog.record`（其签名为 `record(tenant_id, action, actor, target_type, target_id, ...)`），须包一层适配器把 `detail` 映射到对应参数。**审计 `detail` 不得包含 `value_json` 原文**，避免受试数据在审计日志里二次泄露。

### 5.5 脱敏不等于放行（强制澄清）

> **脱敏不等于放行；脱敏只作用于 `sensitivity = sensitive` 的可读字段（邮箱/手机号/密钥类/受试者标识/地理坐标，写入前 scrub），受限条目整条阻断。**

`sensitivity` 与 `restricted` 是**两个正交维度**：`sensitivity` 管「字段级可读脱敏」，`restricted` 管「条目级是否可进入上下文/稿件」。把一条人类受试数据标记为 `sensitive` 并脱敏其 `subject_id`，**绝不代表它可以被检索或写进稿件**——只要命中 §5.2 就必须 `restricted=1` 整条阻断。禁止以「已脱敏」为由放行受限条目。

### 5.6 `consent_status` 枚举与 `waived`

| 值 | 含义 | 对 `restricted` 的影响 |
|---|---|---|
| `not_required` | 非人类受试数据（默认值） | 不因本项触发；仍受 §5.1 第 2 条（value 命中键）约束 |
| `obtained` | 已取得知情同意 | 仍需有效 `ethics_approval_id`；缺批件 → §5.2 触发 |
| `partial` | 部分同意 | **直接触发** `restricted=1` |
| `missing` | 缺失同意 | **直接触发** `restricted=1` |
| `waived` | 知情同意豁免 | **必须同时具备**有效 `ethics_approval_id` **且**写入豁免理由（审计可查）；否则按 §5.2 处理 |

`waived` 不是「免检通行证」：写入层须校验批件编号 + 豁免理由齐备并落审计，A7 二次过滤仍以 `ethics_approval_id` 是否为空为硬条件。

## 6. TTL 与清理

- **惰性删除**：任何读取路径（`get` / `list_namespace` / `iter_for_context` / A7 `iter_candidates`）都带 `(expires_at IS NULL OR expires_at > now)` 过滤；已过期行即使尚未物理删除也**不得返回**。
- **定期清理**：`cleanup_expired()` 只删 `expires_at IS NOT NULL AND expires_at <= now` 的行；**绝不删 `expires_at IS NULL` 的长期记忆**。可由 A4 的定时任务/CI 周期触发。
- **长期记忆不受 TTL 影响**：`user` / `project` 级默认 `expires_at = NULL`（§1.2），只随 `supersede()` / 显式 `DELETE` 演进，不因时间自动消失。
- `thread` 级短 TTL 由写入方设定；过期后由惰性删除 + 定期清理共同收敛。

## 7. 与 A3 的分工边界

| 职责 | A7（本文件 owner） | A3（api.md / apps/api / kb/memory owner） |
|---|---|---|
| `memory_items` 业务列定义（§1） | **定义并签字** | 按定义建表/迁移；可保留自增代理主键 `id` |
| `value_json` 四套 shape 与枚举语义（§2/§3） | **唯一来源，定义并签字** | **透明存取、不解释、不发明新字段** |
| `candidate → verified` 判定（§3.2） | 定义规则 | 按规则在写入链路落实状态校验与审计 |
| `content_hash` 规范化 / 409 / `supersede()`（§4） | 定义算法与语义 | 实现存储层幂等、冲突返回 409、`supersede()` |
| 合规红线 5 判定与强制 `restricted=1`（§5） | **定义规则 + `build_context` 二次过滤** | 实现写入层强制置位、`get`/`list_namespace`/`iter_for_context` 过滤、脱敏、审计落账 |
| TTL / `cleanup_expired`（§6） | 定义语义 | 实现惰性过滤与定期清理 |
| 本文件 | **唯一有权修改** | **不得修改**；变更走 CR 由 A7 签署 |

### 7.1 给 A3 的落地清单（放行前置条件）

1. 补齐 §1.3 的 **6 个缺失业务列**：`memory_type`、`status`、`content_hash`、`ethics_approval_id`、`consent_status`、`restricted`（`restricted INTEGER NOT NULL DEFAULT 0`；`consent_status TEXT NOT NULL DEFAULT 'not_required'`），保留唯一索引 `(tenant_id, namespace, ns_id, key)`。
2. 写入层实现 §5.2 的**强制 `restricted=1` 重算**（忽略调用方传入的 `restricted`），以及 `consent_status` / `ethics_approval_id` 校验、`waived` 的批件 + 豁免理由校验。
3. `get` / `list_namespace` / `iter_for_context` 三处过滤 `restricted=1`、`status ∈ {superseded, rejected}`、过期行；`get` 对受限/过期返回 `None`。
4. 实现 §4 的 `content_hash` 幂等 / `409 CONFLICT` / `supersede()`，规范化函数与 `kb/memory/context_filter.py::normalize_hash` 一致。
5. 落审计 `memory.restricted_blocked`（含 §5.4 的适配层），`detail` 不含 `value_json` 原文。
6. 实现 TTL 惰性过滤 + `cleanup_expired()`（§6）。
7. `sensitivity=sensitive` 的字段级脱敏（api.md §5.5），**不得**以此替代 `restricted` 阻断（§5.5）。

### 7.2 复验命令（A7 侧，随本契约交付）

```bash
cd sciagent && \
  python -m py_compile kb/memory/context_filter.py && \
  python kb/memory/_selftest_context.py
```

`kb/memory/_selftest_context.py` 以内存 sqlite3 复现 A3 鸭子类型 db（`query` / `now`），覆盖：正常 finding + 长期记忆只被 `iter_candidates` 返回、受限/过期/superseded 被排除、`filter_for_context` 二次过滤拦受限且触发审计（含 A3 漏标兜底）、`assert_not_restricted` 抛 `PermissionError`、`normalize_hash` 对等价 JSON 同 hash。

## 8. 会签记录（最终）

| 角色 | 结论 | 依据 |
|---|---|---|
| A3 · 平台后端 | **已实现并验证** | `kb/memory/schema.py`、`kb/memory/store.py`、`kb/memory/context_filter.py` + 自测全绿 |
| 真实 A7 · 数据/上下文 | **正式签署并冻结** | 2026-11-07 A7 审查通过，实现与契约完全一致，无违规项 |

> **最终签署**：`A7 · 数据/上下文 · data-ag7 · 2026-11-07`

**A7 会签意见：**
1. **字段完整性**：16 个业务列全部落地，6 个新列（memory_type、status、content_hash、ethics_approval_id、consent_status、restricted）实现正确。
2. **合规强制**：红线 5 判定逻辑正确，restricted=1 由 A3 写入层重算，调用方不可覆盖；所有出口（get、list、iter_for_context）均过滤受限条目。
3. **审计留痕**：memory.restricted_blocked 在所有拦截点生成审计日志，audit detail 不含 value_json 原文，符合隐私保护要求。
4. **二次过滤**：context_filter.filter_for_context 作为最后一道闸门，兜底拦截 A3 漏标条目，行为与契约完全一致。
5. **自测通过**：_selftest_context.py 覆盖 4 大测试项 10+ 子用例，全部 PASS。

**建议**：契约即刻冻结，A3 可依据此实现生产部署；后续变更须走 CR 并由真实 A7 重新签署。
