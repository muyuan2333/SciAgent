# 远程沙箱对接说明（A3）

## 一句话

平台**不内置**代码执行环境，只提供对接**已有云端沙箱**的客户端：
配好地址就能执行代码、并在 `compute` 节点做独立复算对账；没配就如实说「未配置」，
不会假装跑过。

## 为什么这样设计

在服务进程里 `exec` 用户代码，等于把平台变成提权入口——能读环境变量（里面有模型
`api_key`）、能读本地文件、能探测内网。所以执行必须发生在**平台之外**：

```
sciagent(本进程)  --HTTP-->  你的云端沙箱  -->  容器/VM 里执行
      ↑ 只发请求、收结果            ↑ 隔离边界在这一侧
```

平台这一侧只有 `apps/api/sandbox.py`（约 250 行）：拼请求、切超时、抹 token、如实报错。

## 配置

| 环境变量 | 必填 | 说明 |
|---|---|---|
| `SCILOOP_SANDBOX_URL` | 是 | 沙箱基址，如 `https://sandbox.example.com/api` |
| `SCILOOP_SANDBOX_TOKEN` | 视服务 | Bearer token；只写进请求头，不进日志、不回传前端 |
| `SCILOOP_SANDBOX_TIMEOUT` | 否 | 单次执行超时秒数，默认 30，上限 300 |
| `SCILOOP_SANDBOX_MAX_OUTPUT` | 否 | stdout/stderr 各截断字符数，默认 20000 |
| `SCILOOP_SANDBOX_ALLOW_LOOPBACK` | 否 | 置 `1` 才允许环回/内网地址。**仅测试用**，线上开等于自带内网探测器 |

设置后重启服务即可，无需改代码。

## 对接契约

你的沙箱需要提供两个端点（字段名不必完全一致，见下）：

### 1. 健康探测

```
GET {base}/health        （也接受 /healthz，以及直接 GET {base}）
→ 2xx 即视为可用
```

### 2. 执行

```
POST {base}/execute
Content-Type: application/json
Authorization: Bearer <token>

{"code": "print(1+1)", "language": "python", "timeout": 30}
```

期望响应（200）：

```json
{"stdout": "2\n", "stderr": "", "exit_code": 0, "duration_ms": 12}
```

**宽容解析**（对接别人的服务，不指望字段名一致）：

| 我们接受的键 | 说明 |
|---|---|
| `stdout` / `output` / `std_out` | 标准输出 |
| `stderr` / `error` / `err` | 标准错误 |
| `exit_code` / `exitCode` / `code` / `returncode` | 退出码 |
| `duration_ms` / `durationMs` / `elapsed_ms` | 耗时 |
| 外层 `result` 对象 | 若响应是 `{"result": {...}}`，会往里再看一层 |

**判定规则**：`exit_code == 0` 才算 `ok=true`。响应里既没有 `stdout` 也没有
`exit_code`（例如只回 `{"status": "queued"}`）→ 判 `SANDBOX_BAD_RESPONSE` 失败，
**不会返回空输出冒充「执行成功但没输出」**。

## 平台侧接口

| 端点 | 权限 | 说明 |
|---|---|---|
| `GET /v1/tools/sandbox/status` | 登录用户 | `configured` / `reachable` / `url_host` / `has_token`；未配置时**不发任何请求** |
| `POST /v1/tools/sandbox/execute` | admin | `{code, language?, timeout?}` → 执行结果；执行前落审计 |

`execute` 要 admin 的理由：它没有工具白名单兜底，等于允许提交任意代码。

前端「科研工具」面板里有状态卡片，显示的永远是后端**真探测**的结果。

## 编排里的用法

`compute` 节点（`a9.compute`）在配了沙箱时会做一次**独立复算**：

1. 本地 `_summarize(ctx)` 算出 `n_evidence` / `traceable_ratio` / `confidence_mean`；
2. 把证据的 `confidence` / `year` / `traceable` 传给沙箱，跑一段只做统计的脚本；
3. 两边数字对账，结果写进 `analysis.json` 的 `sandbox_crosscheck`：
   - `ok`：一致；
   - `mismatch`：不一致，同时发一条 `format.issue` 说明差异，**不悄悄用本地值覆盖**；
   - `failed` / `not_configured`：如实记录原因。

沙箱脚本只吃我们传进去的 JSON，**不读文件、不联网**——复算不是给沙箱开权限。

## 已验证 / 未验证

**已验证**（`apps/api/tests/test_sandbox.py`，14 项）：

- 未配置 → `configured=false`、`execute` 返回 `NOT_CONFIGURED`，不发请求；
- 配置可达 → 状态与执行都正常；
- 宽容字段名（`output` / `returncode`）；
- 非零退出码 → `ok=false` 且带回 stderr；
- 非 JSON / 无执行痕迹 → `SANDBOX_BAD_RESPONSE`；
- HTTP 500 的错误串里若含 token → 被抹成 `***`；
- 环回地址默认被拒（`URL_REJECTED`）；
- 代码超长 → `BAD_REQUEST`；
- 路由：状态任意用户可读，执行非 admin 返回 403。

**未验证**：与某一家具体商业沙箱（E2B / Modal / 自建 Jupyter）的端到端联调——
手头没有账号。契约按通用 HTTP 设计，接任意一家只需提供上面两个端点；
如果你有现成服务，配好 4 个环境变量后跑一次
`curl -X POST /v1/tools/sandbox/execute -d '{"code":"print(1)"}'` 即可确认。

## 明确不做

- 不在本进程执行代码（安全边界问题，见上）；
- 不提供内置容器/镜像管理；
- 不做结果缓存与队列，超时即失败并把原因带回。
