# 工作流观测数据与执行契约

版本：v0.1  
状态：待团队评审  
原则：可追溯、可恢复、可重放视图、不可重放副作用

## 1. 核心实体

```mermaid
erDiagram
    PROJECT ||--o{ SPEC_REVISION : has
    SPEC_REVISION ||--o{ PLAN_REVISION : plans
    PLAN_REVISION ||--o{ RUN : executes
    RUN ||--o{ TASK_RUN : contains
    TASK_RUN ||--o{ ATTEMPT : retries
    ATTEMPT ||--o{ ARTIFACT : produces
    RUN ||--o{ RUN_EVENT : emits
    TASK_RUN ||--o{ RUN_EVENT : relates
    RUN ||--o{ APPROVAL : requests
    ARTIFACT ||--o{ ARTIFACT_LINK : consumed_by
```

| 实体 | 含义 | 关键约束 |
|---|---|---|
| Project | 项目边界 | 稳定 Project ID |
| SpecRevision | 已确认规格版本 | 不可变，带内容 Hash |
| PlanRevision | 已冻结任务计划 | 不可变，带计划 Hash 和 Profile 快照 |
| Run | 对某个 PlanRevision 的一次实际执行 | 不复用 Run ID；记录启动环境 |
| TaskRun | Run 内某个任务的可变投影 | `(run_id, task_id)` 唯一 |
| Attempt | 一次任务尝试 | 只追加；重试创建新编号 |
| Artifact | 受版本管理的执行产物 | 内容寻址/Hash；绑定生产 Attempt |
| Approval | 人工审批实例 | 绑定任务、策略、决策人、理由 |
| RunEvent | 已提交的运行事实 | 每 Run 内 `seq` 单调唯一 |
| ArtifactLink | Artifact 消费关系 | 指向 consumer TaskRun/Attempt |

## 2. 标识与关联

| 标识 | 作用 |
|---|---|
| `correlation_id` | 串联讨论、规格、计划、运行，建议由项目/需求工作项产生 |
| `trace_id` | 与 OpenTelemetry 兼容的跨组件追踪 ID |
| `span_id` | 一次模型、工具或校验调用的追踪片段 |
| `run_id` | 一次执行边界，同时是 SSE 与事件游标分区 |
| `task_id` | PlanRevision 内稳定的任务 ID |
| `attempt_id` | 某个任务一次不可覆盖的尝试 |
| `event_id` | 全局幂等键，建议 UUIDv7 |

系统不得只凭任务名称关联。所有跨层查询使用稳定 ID 或内容 Hash。

## 3. Run 状态

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> QUEUED
    QUEUED --> RUNNING
    RUNNING --> PAUSING
    PAUSING --> PAUSED
    PAUSED --> RUNNING
    RUNNING --> CANCELING
    CANCELING --> CANCELED
    RUNNING --> SUCCEEDED
    RUNNING --> FAILED
    RUNNING --> INTERRUPTED
    INTERRUPTED --> RUNNING: recover
    INTERRUPTED --> FAILED: unrecoverable
```

`SUCCEEDED/FAILED/CANCELED` 为 Run 终态。已终态 Run 不允许重新进入 RUNNING；继续执行创建新 Run。

## 4. TaskRun 状态

| 状态 | 含义 | 典型下一步 |
|---|---|---|
| `PENDING` | 依赖尚未满足 | 等待上游 |
| `READY` | 依赖满足且可派发 | 等待并发槽位 |
| `RUNNING` | 已有活动 Attempt | 等待回执 |
| `WAITING_APPROVAL` | 业务产物等待人工决策 | 通过、驳回或取消 |
| `SUCCEEDED` | 产物和校验均通过 | 释放下游 |
| `FAILED` | 当前执行失败 | 重试、修订或终止 Run |
| `BLOCKED` | 上游失败/审批拒绝/输入不可解析 | 人工处理或取消 |
| `SKIPPED` | 按显式分支规则跳过 | 记录原因 |
| `CANCELED` | 用户或上游取消 | 进入复盘 |

状态变更必须满足集中定义的状态机；前端按钮只展示服务端返回的 `allowed_actions`。

## 5. 事件信封

建议所有事件使用统一信封：

```json
{
  "schema_version": "1.0",
  "event_id": "019b8b1c-6e82-7f21-9ce6-d3bd891f7a10",
  "run_id": "run_01J_R8K5YR",
  "seq": 42,
  "type": "task.attempt.failed",
  "occurred_at": "2026-11-30T10:00:12.347+08:00",
  "recorded_at": "2026-11-30T10:00:12.412+08:00",
  "correlation_id": "prj_meeting_room",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "span_id": "00f067aa0ba902b7",
  "actor": {
    "kind": "runtime",
    "id": "executor-local-1"
  },
  "task_id": "task_validate_conflicts",
  "attempt_id": "att_0007",
  "severity": "error",
  "payload": {
    "error_code": "TOOL_TIMEOUT",
    "duration_ms": 30000,
    "retryable": true,
    "attempt_no": 2,
    "diagnostic_ref": "log_01J9Y2"
  }
}
```

### 5.1 字段要求

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema_version` | 是 | 事件结构版本 |
| `event_id` | 是 | 幂等键，重复提交返回已有事件 |
| `run_id` | 是 | 事件所属 Run |
| `seq` | 是 | 服务端事务分配，每 Run 单调递增 |
| `type` | 是 | 命名空间事件类型 |
| `occurred_at` | 是 | 业务发生时间 |
| `recorded_at` | 是 | 服务端落库时间 |
| `trace_id/span_id` | 建议 | 跨组件关联 |
| `actor` | 是 | user/agent/tool/runtime/reviewer/system |
| `task_id/attempt_id` | 按事件 | 任务相关事件必填 |
| `severity` | 是 | debug/info/warning/error/critical |
| `payload` | 是 | 小型结构化增量，禁止塞大文件 |

## 6. 事件字典

| 域 | 事件类型 |
|---|---|
| Run | `run.created`, `run.queued`, `run.started`, `run.paused`, `run.resumed`, `run.canceling`, `run.succeeded`, `run.failed`, `run.interrupted`, `run.canceled` |
| Task | `task.ready`, `task.started`, `task.waiting_approval`, `task.succeeded`, `task.failed`, `task.blocked`, `task.skipped`, `task.canceled` |
| Attempt | `attempt.started`, `attempt.heartbeat`, `attempt.finished`, `attempt.failed`, `attempt.timed_out`, `attempt.abandoned` |
| Agent | `agent.requested`, `agent.responded`, `agent.output_invalid`, `agent.retry_scheduled` |
| Tool | `tool.requested`, `tool.started`, `tool.progress`, `tool.succeeded`, `tool.failed`, `tool.denied` |
| Artifact | `artifact.created`, `artifact.validated`, `artifact.rejected`, `artifact.linked` |
| Human | `approval.requested`, `approval.granted`, `approval.rejected`, `run.pause_requested`, `run.cancel_requested`, `task.retry_requested` |
| System | `checkpoint.saved`, `snapshot.repaired`, `budget.exhausted`, `runtime.warning` |

事件类型可以向后扩展。消费者遇到未知类型时保留并显示通用信息，不能破坏游标。

## 7. 并发、顺序与幂等

### 7.1 序号分配

- `(run_id, seq)` 唯一，`seq` 从 1 开始。
- 所有事件、快照和业务结果在同一个数据库事务中提交。
- 并行任务完成先后决定事件顺序，但不决定业务合法性。
- 不要求事件顺序等于时间戳顺序；展示使用服务端 `seq`，诊断使用 `occurred_at`。

### 7.2 重复和迟到回执

每个执行调用携带 `run_id + task_id + attempt_id`。服务端按 Attempt 身份去重：

- 同一结果重复提交：返回已有结果，不追加第二个终态事件。
- 旧 Attempt 在重试后返回：保留为诊断事件，不推进当前 TaskRun。
- 未知 Attempt：拒绝写入业务状态。
- 输入 Hash 不一致：拒绝执行或标记 stale，不能混用。

### 7.3 命令幂等

所有 REST 写命令要求 `Idempotency-Key`。同键同体回放原响应；同键异体返回冲突。命令先校验当前状态和版本，再提交事件与快照。

## 8. 快照与恢复

### 8.1 快照内容

`GET /runs/{run_id}` 至少返回：

```json
{
  "run": {
    "id": "run_01J_R8K5YR",
    "status": "RUNNING",
    "snapshot_seq": 42,
    "plan_revision_id": "plan_rev_7",
    "plan_hash": "sha256:...",
    "correlation_id": "prj_meeting_room"
  },
  "tasks": [],
  "attempts": [],
  "approvals": [],
  "artifacts": [],
  "counters": {
    "completed": 3,
    "failed": 1,
    "retrying": 1
  },
  "allowed_actions": ["pause", "cancel", "retry_task"]
}
```

### 8.2 客户端恢复算法

1. 请求 Run 快照，保存 `snapshot_seq`。
2. 建立 SSE，携带 `Last-Event-ID=run_id:snapshot_seq`。
3. 正常收到更大的 `seq` 时应用增量。
4. 收到 `seq <= current_seq`：按 `event_id` 去重后忽略。
5. 发现 `seq > current_seq + 1`：断开并重取快照，避免猜测中间状态。
6. 连接恢复失败时继续轮询快照，并显示“降级连接”而非伪造实时状态。

### 8.3 服务端重启

启动时：

- 将没有心跳且租约过期的活动 Attempt 标记为 `INTERRUPTED`。
- 可恢复任务进入重试或恢复检查点。
- 不可确认副作用的调用不自动重复执行，转为待人工确认。
- 补齐状态投影并记录 `runtime.recovered` 事件。

## 9. API 草案

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/v1/plan-revisions/{id}/runs` | 从冻结计划创建 Run |
| GET | `/api/v1/runs/{id}` | 读取状态快照与 `snapshot_seq` |
| GET | `/api/v1/runs/{id}/events?after_seq=` | 分页读取历史事件 |
| GET | `/api/v1/runs/{id}/stream` | SSE 实时推送 |
| POST | `/api/v1/runs/{id}/actions` | 暂停、恢复、取消等 Run 命令 |
| POST | `/api/v1/runs/{id}/tasks/{task_id}/actions` | 重试、跳过、提交审批结果 |
| GET | `/api/v1/runs/{id}/report` | 复盘语义数据和指标 |
| GET | `/api/v1/runs/{id}/export` | 导出事件、报告和清单 |
| GET | `/api/v1/workflows/profiles` | 列出已注册 Workflow Profile |

路由命名可在契约评审时调整，但资源边界和执行语义保持稳定。

## 10. 指标与复盘

### 10.1 基础指标

| 指标 | 定义 |
|---|---|
| `run_duration_ms` | Run 终态时间 - 启动时间 |
| `task_queue_wait_ms` | Task 变 READY 到首 Attempt 开始 |
| `attempt_duration_ms` | Attempt 开始到终态 |
| `retry_count` | Task 的失败 Attempt 数 |
| `approval_wait_ms` | 发起审批到人工决策 |
| `artifact_validation_failures` | 校验拒绝次数 |
| `token_input/output` | 按 Agent 调用记录 |
| `estimated_cost` | 按配置价格计算，未知时为空 |
| `critical_path_ms` | 计划依赖图上的最长实际关键路径 |
| `human_intervention_count` | 人工决策和手工重跑次数 |

### 10.2 可重建性验证

使用事件账本在测试中重建 `seq=N` 时的 Run/Task 状态，并与同一时点保存的快照比较。验收至少覆盖：

- 并行任务乱序完成。
- 失败后重试成功。
- 审批等待后通过或驳回。
- 取消时存在在途任务。
- SSE 缺号后快照修复。
- 重启后处理未知工具回执。

## 11. 安全、隐私与保留

- 工具调用必须使用注册过的 Adapter，并应用目录、网络、时间和资源限制。
- 输入输出优先保存引用与 Hash；大内容放 Artifact Store。
- API Key、Cookie、Authorization 等字段在事件落库前脱敏。
- 用户原文、模型原文和日志分别配置保留期限。
- 导出报告默认使用摘要；需要原文时由有权限用户显式选择。
- 审批记录包含身份、时间、理由和绑定版本，不允许事后无痕覆盖。

## 12. 契约冻结门槛

首次冻结前，A/契约 owner 必须获得以下 Review：

- D：状态机、序号、领取、重试和恢复是否可实现。
- E：事务、索引、迁移、幂等和 SSE 游标是否可落库。
- B：DTO 是否足够驱动运行画布、详情和复盘，不需前端猜测。
- C：Agent/Tool 回执是否覆盖真实模型和受限工具。
- F：关键失败路径是否可自动化验收。
