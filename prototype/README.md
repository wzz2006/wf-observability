# Prototype

本目录包含当前可独立运行的完整纵向原型。后续业务主代码仍采用增量扩展：

- 执行、事件、Run API、SSE 和观测界面在 `SE-lib-main` 内实现。
- 讨论工作台在 `muti-agent-discussion-main` 内保持独立，通过签收 API/JSON 交接。
- 本目录保存启动样例、故障注入、联调夹具和跨仓数据转换脚本，不复制两个现有应用。

## 当前功能

- `wf_observe/models.py`：Run、Task、Attempt、Tool、Approval、Artifact 状态。
- `wf_observe/reducer.py`：事件状态机、序号连续性、幂等跳过和快照投影。
- `wf_observe/event_log.py`：JSONL/JSON 事件载入与基础信封校验。
- `wf_observe/demo.py`：命令行事件重放。
- `wf_observe/runtime.py`：持久化事件账本、模拟执行器、交互命令和复盘计算。
- `wf_observe/server.py`：零第三方依赖的本地 REST API、SSE 与静态前端服务。
- `web/`：运行列表、实时流程画布、节点检查器、事件时间线、历史回放和复盘页。

示例流程为“准备 -> 两个并行校验 -> 汇总”。可创建三种场景：

| 场景 | 可观察行为 |
|---|---|
| 正常完成 | 并行任务执行、工具调用、产物校验和终态 |
| 失败重试 | 冲突校验首次超时，任务进入 FAILED，人工重试后创建 Attempt 2 |
| 人工审批 | 汇总任务等待审批；通过后继续，驳回后阻止交付并终止 Run |

所有 Run 都支持暂停、恢复、取消、SSE 增量、历史事件、任意 `seq` 回放和复盘 JSON 导出。事件持久化到 `prototype/.data/*.jsonl`，重启后重新投影；未完成的 Run 会记录为 `INTERRUPTED`。

## 运行

从仓库根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start.ps1 -OpenBrowser
```

打开 <http://127.0.0.1:8000>。

也可以只启动后端：

```powershell
python -m prototype.wf_observe.server --host 127.0.0.1 --port 8000
```

命令行重放与验证：

```powershell
python -m prototype.wf_observe.demo --at-seq 17
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify.ps1
```

## 基于冻结计划的执行服务

配置后可通过 `POST /api/v1/execution-runs` 读取 A 的签收凭证和 B 已保存的计划与执行绑定。运行事件、快照与幂等回执保存到 `execution.sqlite3`。`POST /api/v1/runs` 继续用于内置模拟演示。

从仓库根目录启动。使用每个执行服务独占的数据目录，配置文件保存在本机。

```powershell
python -m prototype.wf_observe.server --host 127.0.0.1 --port 8010 --data-dir D:/AI_Lab/wf-run-data --execution-config D:/AI_Lab/wf-execution.json
```

| 配置项 | 值 |
| --- | --- |
| `discussion_url`、`planning_url` | A、B 的可信 API 基址，例如 `http://127.0.0.1:8003` 和 `http://127.0.0.1:8002` |
| `profiles[profile_id]` | 工作流配置，包含 `id/version/execution/approvals`。`execution` 指定 `max_concurrency`、`max_attempts` 和 `task_timeout_seconds` |
| `targets[target_id]` | `repo` 为目标 Git 仓库的绝对路径，`base_commit` 为固定的完整提交，`max_agent_launches` 为真实编程尝试额度 |
| `targets[target_id].check_commands` | 已登记验证命令，格式为命令 ID 到参数数组，例如 `{"todo.unit":["python","-B","-m","unittest","discover","-s","tests"]}` |
| `targets[target_id].codex_command` | 可选的 Codex CLI 参数前缀，默认从本机解析 `codex` |

启动请求包含 `session_id`、`draft_id`、`plan_revision_id`、`binding_id` 和 `mode`，并带 `Idempotency-Key`。`MOCK` 使用固定回执。`REAL` 的开发任务先验证工作区沙箱，再启动 Codex 和独立验证。沙箱预检失败时记录 `CHECK_SANDBOX_UNAVAILABLE`，可在有可用工作区沙箱的主机复测。

Run 可沿用 `/runs/{id}`、`/events`、`/stream` 和 `/report` 查看。`/runs/{id}/context` 返回冻结版本和当前允许的任务操作。真实运行的暂停、恢复、取消、重试与审批需要当前 `expected_seq` 和 `Idempotency-Key`，审批附 `approval_id` 和理由。

D 以 `execute(request) -> AttemptResult` 注册 `delivery.integrate/test/build`。处理器用 `ExecutionService.register_artifact` 登记本次尝试的产物，回传该引用。需要在途取消时，用 `attempt_cancellation(run_id, task_id, attempt_id)` 获取信号。真实 Run 创建前检查所需处理器。

离线测试覆盖三仓契约样例、并行与汇合、重试和恢复、真实 Git 补丁格式及 D 产物登记。启动命令、处理器归属和验收条件见[公共契约](../docs/main-control/03-contracts.md)和[任务书](../docs/main-control/05-work-packages.md)。

## API

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/runs` | Run 列表和进度 |
| POST | `/api/v1/runs` | 创建正常、重试或审批场景 |
| GET | `/api/v1/runs/{id}?at_seq=` | 当前或历史快照 |
| GET | `/api/v1/runs/{id}/events` | 增量历史事件 |
| GET | `/api/v1/runs/{id}/stream` | SSE 实时事件 |
| POST | `/api/v1/runs/{id}/actions` | 暂停、恢复、取消 |
| POST | `/api/v1/runs/{id}/tasks/{task}/actions` | 重试、通过或驳回 |
| GET | `/api/v1/runs/{id}/report` | 事后复盘 |
| GET | `/api/v1/workflows/profiles` | 两套 Workflow Profile |

服务默认只监听 `127.0.0.1`。当前模拟执行器用于验证观测协议和交互闭环，不执行任意 Shell 或外部副作用。

`--at-seq` 用于重建任意事件位置的状态，不重新执行任何模型或工具副作用。
