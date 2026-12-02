# 打包后能不能「拿到就能用」——可移植性检查（2026-11-10）

> 目的：把 EXE 发给另一个人，他双击能不能直接用；有没有绑死在我这台机器上的东西。
> 口径：只写**实际查过**的；没查的不写「应该没问题」。

## 一、结论先说

基本可以「双击就用」，但有 3 个前提要说清（见文末「给对方的话」）。
本轮实测修掉了 2 个真问题（中文字体、免密登录的绑定边界），并补了 3 处提示文案。

## 二、逐项检查

| 项 | 结果 | 证据 / 位置 |
|---|---|---|
| 硬编码绝对路径（`D:\...`、用户名） | **无** | 全仓 `grep` 未命中业务代码（只有文档示例与占位提示） |
| 硬编码 API key / token | **无** | 只命中 node_modules 里的 CSS 类型定义 |
| 数据目录 | 按用户 | `launcher.default_data_dir()`：`%LOCALAPPDATA%\SciAgent` → `%APPDATA%` → `~/.sciagent` |
| 数据库位置 | 按用户 | 启动器设 `SCILOOP_DB_DSN=sqlite:///<data_dir>/sciagent.db`；不写进安装目录 |
| 令牌密钥 | **每台机器独立生成** | `ensure_secret()` 写 `<data_dir>/token.secret`；不从包里带 |
| 端口 | 自动避让 | `pick_port()` 从默认端口起逐个 `bind` 试探，命中占用就换 |
| 绑定地址 | 默认 `127.0.0.1` | `--host` 默认环回；本轮改为**非环回时关闭免密登录** |
| env 自举 | 双击即可 | `configure_env()` `setdefault` 了 `SCILOOP_ENV=dev`、`ORCHESTRATOR=1` 等，不需要用户配环境变量 |
| 界面运行时 | 有回退 | 优先 WebView2（Win10/11 预装）；pywebview 不可用时退默认浏览器 |
| VC++ 运行库 | 自带 | 包内含 `VCRUNTIME140.dll` / `MSVCP140.dll` |
| 角色声明 `roster.yaml` | 已打包 | spec 的 `datas` 里显式加入；真机 `GET /v1/agents/roles` 返回 10 个角色 |
| 前端资源 | 已打包 | `_internal/apps/web/build`；真机校验静态资源缺失 0 |
| 夹带本地配置 | **无** | 包内找不到 `config.json` / `.env`；首启是「未配置模型」状态 |
| 夹带测试产物 | 无（zip 层面） | zip 只打 `dist/SciAgent/`，`_verify_data` 未进包 |
| Node.js | **需要时才需要** | 仅「一键接入 MCP」的 stdio 模板要 `npx`；不用 MCP 完全不依赖 |

## 三、本轮修掉的 2 个真问题

### 1. 中文图表标题会变成方块（已修）

matplotlib 默认 DejaVu Sans 不含 CJK。此前 `/v1/tools/plot` 画「脱靶率」这类标题时，
图里是一排 □，接口照样返回 200——**用户只能自己发现图是坏的**。

修法：`_configure_fonts()` 按平台顺序探测真实存在的 CJK 字体
（微软雅黑 / SimHei / Noto Sans CJK / 文泉驿 / 苹方…），装进 rcParams；
同时 `axes.unicode_minus=False`（中文字体常缺 U+2212，不设负号也是方块）。
一个都探测不到就返回空串、**不改字体列表去骗渲染**——图里有方块是事实。

验证：`test_plot_api.py` 新增 3 条（含「渲染中文标题后不允许出现 missing from font 警告」），
全量测试的 143 条警告里原本大量 `Glyph ... missing` 现已消失。

### 2. `--host 0.0.0.0` 会把免密登录暴露到局域网（已修）

启动器原先无条件 `SCILOOP_ALLOW_DEV_LOGIN=1`。桌面版默认绑 `127.0.0.1` 时没事，
但一旦有人用 `--host 0.0.0.0` 想「给同事看看」，同网段任何人打开浏览器就能免密进入
——等于把数据目录对外开放。

修法：`configure_env(data_dir, host)` 只在环回地址上开免密登录；非环回时移除该变量并打警告。
显式设置 `SCILOOP_ALLOW_DEV_LOGIN` 的自建部署仍尊重用户选择（不覆盖）。

验证：`test_launcher_secret.py` 新增 3 条（环回三种写法都开；`0.0.0.0` 关掉；
关掉登录但 `token.secret` 仍要落盘）。

## 四、顺带补的提示文案

| 场景 | 之前 | 现在 |
|---|---|---|
| 机器没装 Node，选了 MCP 文件系统模板 | 「命令不存在：npx」 | 说明需要 Node.js、给官网、并提示可改用 HTTP 传输 |
| 没装 uv | 「命令不存在：uvx」 | 提示安装 uv |
| 没有 Python | 「命令不存在：python」 | 提示确认 PATH |

（`npx.CMD` 这种 Windows 真实可执行名也识别，测试覆盖。）

## 五、对方拿到后要注意的 3 件事

1. **未配置模型时能跑流程，但内容是内置演示文案**——需在「设置」里填
   `base_url / api_key / model`（OpenAI 兼容）。
2. **MCP stdio 模板需要 Node.js**；不想装就用 HTTP 传输填服务地址。
3. **Windows SmartScreen**：EXE 未签名，首次运行会弹「已保护你的电脑」，
   点「更多信息 → 仍要运行」。这是签名问题，不是程序问题。

## 六、没验证的部分（不打包票）

- **未在另一台干净机器上实测**：以上结论来自本机 + 代码检查 + 打包脚本行为，
  没有在无 Python、无 Node、全新 Windows 用户下双击验证过。
- 若目标机器没有 WebView2 且 `--browser` 也没法用（无默认浏览器），界面打不开；
  这种极端情况未测。
- 杀软误报未测（PyInstaller 单目录包常见误报，未做签名）。

---

*检查人：A3 · 平台后端 · 2026-11-10 15:20*
