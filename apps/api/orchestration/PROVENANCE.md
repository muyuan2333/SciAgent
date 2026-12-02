# A9 编排引擎源码来源说明

## vendor/ 目录

`vendor/` 下 10 个文件（2,418 行）是 **A9 编排引擎的逐字副本**，未做任何逻辑修改。

| 项 | 值 |
|---|---|
| 来源工作区 | `sciagent` |
| 来源路径 | `agent/orchestrator/` |
| 复制时间 | 2026-11-08 |
| 校验 | 复制后 `wc -l` 合计 2,418 行，与源目录一致；该目录自带 110 个测试在源工作区全部通过 |

### 为什么是副本而不是依赖源路径

1. 桌面端用 PyInstaller 打包，运行时没有 `sciagent` 这个工作区；
   软链/`sys.path` 指向外部目录会导致打包后 ImportError。
2. 跨工作区路径依赖会让「构建成功」依赖于另一台机器上另一个任务的目录状态。

### 同步纪律

- **不要在 `vendor/` 里修 bug**。A9 的归属是共享根 `agent/orchestrator/`；
  要改先改源目录、跑它的 110 个测试，再整体覆盖复制过来。
- A3 自己写的编排逻辑只放在 `orchestration/` 的 `graph.py` / `nodes.py` / `executor.py`，
  不进 `vendor/`。这样下次同步时能整目录替换，不会冲突。

## 依赖

`pydantic>=2`（Task/WorkerProfile 等模型）与 `PyYAML`（roster.yaml）。
两者在运行环境已具备（pydantic 2.14.3 / PyYAML 6.0.3）。

## 缺口说明

源工作区有 `eval/runner.py` 引用 `agent.graph` / `agent.nodes`，但这两个模块**在源目录并不存在**
（实测 `import agent.graph` → `ModuleNotFoundError`）。也就是说 A9 只有调度内核、没有图执行器。

本目录的 `graph.py` + `nodes.py` 就是补这个缺口——A3 侧实现，遵循 A9 的 `Task` / `TaskKind` 契约。
