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
