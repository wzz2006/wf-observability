# 公共接口与数据契约

本文定义 v0.2 联调接口。现有接口和拟新增接口均标出所属仓库。所有跨仓 HTTP 数据使用 UTF-8 JSON，时间采用带时区的 ISO 8601。元数据 JSON 中的 SHA-256 使用 64 位小写十六进制，旧观测投影中的 `sha256:` 前缀由 E 适配。

## 1. 身份与版本

| 字段 | 生成方 | 用法 |
| --- | --- | --- |
| `correlation_id` | A 的 `session_id` | 关联一次讨论、对应规格与计划、其后的多个 Run，同源修订用相同会话 ID |
| `draft_id`、`review_id` | A | 定位确认过的草稿与审查，签收凭证含 `draft_version`、`input_version`、`confirmed_at` 和 `content_hash` |
| `spec_revision_id`、`spec_hash` | B | 保存规格的 ID 和规范化正文摘要 |
| `plan_revision_id`、`plan_hash` | B | 保存计划的 ID 和 `PlanRevision.hash`，布局和显示名独立管理 |
| `binding_id`、`binding_hash` | B | 指向某次计划的执行绑定，用于确定每个任务的真实执行动作 |
| `run_id` | C 创建，E 持久化 | 每次执行唯一，重新执行同一计划会收到新 ID |
| `task_id`、`attempt_id` | B、C | `task_id` 继承计划；同一任务每次尝试分配新 ID，`attempt_no` 从 1 递增 |
| `artifact_id`、`sha256` | E | 指向已登记的输出字节与生产者，同一任务重试生成新的产物记录 |

`project_id` 在 A 和 B 分别管理。交接时用签收凭证、规格版本和计划版本绑定同一个 `correlation_id`，通过这些 ID 查到各自的项目。一个 Run 始终指向创建时的精确版本，后续修订产生新计划和新 Run。

## 2. A → B → 运行服务

| 路径 | 状态 | 请求和结果 |
| --- | --- | --- |
| A `GET /api/v1/discussions/{session_id}`、`GET /api/v1/discussions/{session_id}/activity` | 已有 | 会话视图与讨论活动，提供工作台摘要和跳转来源 |
| A `GET /api/v1/discussions/{session_id}/handoffs/{draft_id}` | 拟新增，A | 返回该次签收的 `SpecHandoff.as_dict()`。成功必须有 `review_verdict=PASS`、`review_id`、`confirmed_at` 和 `content_hash`。无签收记录返回 404 |
| A `POST /api/v1/discussions/{session_id}/handoffs/{draft_id}/submit` | 拟新增，A | 用户选择 B 的目标项目，提交 `{target_project_id, expected_revision}` 与 `Idempotency-Key`。返回 `{target_project_id, spec_revision_id, spec_revision, spec_hash}`，结果归档到该签收稿的交接记录 |
| B `POST /api/v1/projects/{project_id}/spec-revisions` | 已有 | A 复用现有适配器发送 `{expected_revision, content}` 和固定幂等键，返回 `SpecRevision`。以回执 `id/hash` 核对导入 |
| B `GET /api/v1/spec-revisions/{id}` | 已有 | 返回 `SpecRevision` |
| B `GET /api/v1/plan-revisions/{id}/export` | 已有 | 返回 `ExportBundle 1.0`，含 `spec_snapshot`、`policy_snapshot`、`plan_revision` 和 `layout` |
| B `POST /api/v1/plan-revisions/{id}/execution-bindings` | 拟新增，B | 传第 3 节的绑定内容，校验后返回 `201` 及完整 `ExecutionBinding` |
| B `GET /api/v1/plan-revisions/{id}/execution-bindings/{binding_id}` | 拟新增，B | 读回保存的 `ExecutionBinding`，受所属计划 ID 约束 |

A 在提交前核对目标项目，首次导入预期版本为 `0`。重试同次交接沿用同一幂等键。B 返回版本冲突时，工作台显示现版本，由用户确认目标和新预期版本再提交。A 导出和 B 导入用现有结构与规范化算法。签收正文的 `content_hash` 应等于 B 导入保存的 `SpecRevision.hash`。C 用配置好的服务地址读取 A 的签收凭证、B 的规格版本、导出计划包和绑定。创建时校验 A 凭证摘要、B 规格摘要与导出规格正文一致，再核对 `plan_revision.spec_revision_id`、`plan_revision.hash` 和绑定内的计划引用。所有来源记录连同读取时间写入同一 Run 的持久输入。

主控以跨仓样例固定摘要校验。沿用 B 为 `PlanRevision.hash` 定义的规范化输入，`layout` 属于展示数据。`binding_hash` 对 B 归一化后的创建请求计算 SHA-256，序列化为 UTF-8、键排序、紧凑分隔且拒绝 NaN。计算字段为 `schema_version`、`plan_revision_id`、`plan_hash`、`profile_id`、`profile_version`、`target_id` 和按 `task_id` 排序的 `tasks`。B 在同一计划下以 `binding_hash` 去重，C 核对绑定摘要与归属。工作台从可信配置解析上游地址，启动请求只传业务标识。

## 3. ExecutionBinding

现有 `Task` 的 `dependencies`、`inputs`、`deliverables`、`acceptance_criteria` 和需求引用继续用于执行。`ExecutionBinding` 给每个 `task_id` 补充实际执行方式。

| 字段 | 约束 |
| --- | --- |
| `schema_version`、`plan_revision_id`、`plan_hash` | 必填，版本为 `1.0`，计划 ID 和摘要必须与已保存计划一致 |
| `profile_id`、`profile_version`、`target_id` | 必填，指向运行服务配置中已登记的 Profile 版本和目标项目，首轮为 `desktop-software-v1@1.0.0` 和 `desktop-todo` |
| `tasks` | 按 `task_id` 排序的绑定数组，和计划任务一对一 |
| `tasks[].task_id`、`executor_id` | 必填，执行器为 `coding.codex`、`delivery.integrate`、`delivery.test`、`human.approval` 或 `delivery.build` |
| `tasks[].write_paths` | 目标仓相对文件路径数组，使用 `/`。开发任务至少一条，首轮并行开发任务之间互斥，其他任务传空数组 |
| `tasks[].check_ids` | 服务端登记的任务验证命令 ID。开发任务至少一项，其余任务根据执行器可传空数组，D 在各处理器内加载固定测试与构建命令 |
| `tasks[].outputs` | `{deliverable_id, kind}[]`，与该任务在计划里的交付物一对一。类型为 `patch`、`source_revision`、`test_report`、`approval_record`、`executable` 或 `delivery_manifest` |
| `id`、`binding_hash`、`created_at` | B 持久化时生成，创建请求只有其他字段。换绑定内容生成新 ID |

单条任务的绑定示例。完整任务图见[集成验收](06-acceptance.md)。

```json
{
  "task_id": "T01",
  "executor_id": "coding.codex",
  "write_paths": ["todo/store.py", "tests/test_store.py"],
  "check_ids": ["todo.storage-tests"],
  "outputs": [{"deliverable_id": "storage-patch", "kind": "patch"}]
}
```

B 的发布检查覆盖任务 ID、交付物、需求覆盖和前后顺序。C 在入口再次验证与实际 Profile、目标和执行器注册的一致性。打包流程需要对应已验证的集成产物、测试结果和 Profile 要求的审批记录。

## 4. Run 创建、观测与操作

| 作业三接口 | 状态 | 结果 |
| --- | --- | --- |
| `POST /api/v1/execution-runs` | 拟新增，C/E | 调用体见下，核对来源并冻结输入后返回 `201` 和初始 `RunSnapshot`，再由工作线程派发 |
| `POST /api/v1/runs` | 已有 | 按 `profile_id/scenario` 建立演示 Run，作为兼容原型入口 |
| `GET /api/v1/workspaces/{session_id}?plan_revision_id={id}` | 拟新增，E | 返回统一工作台摘要，含 `correlation_id`、讨论、计划、运行概要和可信跳转链接。未选计划时计划状态为 `PENDING`，上游暂不可读为 `UNAVAILABLE` |
| `GET /api/v1/runs/{run_id}/context` | 拟新增，E | 返回来源 ID、摘要、`mode`、Profile、目标和基线提交，历史 Run 以冻结记录响应 |
| `GET /api/v1/runs/{run_id}`、`/api/v1/runs/{run_id}/events`、`/api/v1/runs/{run_id}/stream`、`/api/v1/runs/{run_id}/report` | 已有 | 读取快照、增量、SSE 和复盘。`at_seq` 选择历史快照，事件和 SSE 用 `after_seq` 指定游标 |
| `POST /api/v1/runs/{run_id}/actions`、`POST /api/v1/runs/{run_id}/tasks/{task_id}/actions` | 已有，扩展真实模式 | Run 操作为 `pause/resume/cancel`，任务操作为 `retry/approve/reject`。真实模式额外携带 `expected_seq`，审批须带 `approval_id`，并匹配该审批记录的提交与测试证据 |
| `GET /api/v1/runs/{run_id}/artifacts/{artifact_id}` | 拟新增，E | 返回同 Run 注册且已验证的产物，并设置下载文件名与摘要 |

```json
{
  "session_id": "discussion-001",
  "draft_id": "draft-003",
  "plan_revision_id": "a7e05d2d-29cb-4851-94f5-05682d57176c",
  "binding_id": "f9a9e1cf-ce20-4fb6-ab30-bb87743ef8e2",
  "mode": "REAL"
}
```

- `mode` 为 `MOCK` 或 `REAL`，表示该 Run 的执行方式。`MOCK` 用固定补丁和回执验证同一 DAG。作业二的 `origin_mode` 单独记录。F 对真实 Run 和演示结果使用可辨识的标签。
- 创建真实入口和运行写操作使用 `Idempotency-Key`。同一路径、同一键、同一请求体返回原响应。同键不同请求体返回 `409 IDEMPOTENCY_CONFLICT`。先核对幂等键，再执行游标校验。
- `expected_seq` 取当前快照的 `run.snapshot_seq`。服务用同一事务校验合法状态、游标和审批版本。冲突返回 `409 STALE_SNAPSHOT` 或 `409 ACTION_NOT_ALLOWED`，F 回读快照后允许用户重新操作。快照的 `retry_task` 对应任务接口的 `retry`。
- 来源缺失、摘要不一致或绑定无效返回 `422 SOURCE_MISMATCH` 或 `422 INVALID_BINDING`，附字段路径和短原因。配置好的服务暂不可达返回 `503 SOURCE_UNAVAILABLE`。A、B 原接口沿用各自的现有错误封装。
- 运行中的领域失败走事件，失败数据包含 `code`、`message`、`retryable`。真实接口的错误响应采用 `{"error":{"code":"INVALID_BINDING","message":"缺少任务执行绑定","retryable":false,"path":"/binding_id"}}` 这样的封装，`path` 为 JSON Pointer 或 `null`。后端根据尝试次数、预算、当前审批和输入版本计算合法操作。

### 统一工作台响应

`/workspaces` 返回 `correlation_id`、`discussion`、`plan`、`runs`。前两段均含 `availability`（`PENDING/AVAILABLE/UNAVAILABLE`）和可为空的 `view_url`、`summary`。讨论概要给 `session_id/status/draft_id/confirmed_at`，计划概要给 `spec_revision_id/plan_revision_id/plan_hash/validation_valid`，并提供预览用 `graph={tasks,edges,parallel_batches}`。节点取 B 的任务 ID、名称、阶段和依赖，边沿用 `source/target`。`runs` 为已关联运行的 `{run_id, status, mode}[]`。`/context` 读冻结输入，包含第 6 节的来源字段与每个任务当下可用操作 `task_actions`（以 `task_id` 为键），F 的呈现以服务端返回为准。

## 5. C、D 执行接口与产物

C 通过进程内适配器调用开发执行器或 D 的集成、测试、构建处理器。约定入口为 `execute(request: AttemptRequest) -> AttemptResult`。工作目录、命令解析和产物入库由服务端管理。

| 结构 | 字段和约束 |
| --- | --- |
| `AttemptRequest` | `run_id, task_id, attempt_id, attempt_no, executor_id, target_id, base_commit, workspace_dir, task, binding, inputs, timeout_seconds`。`task` 来自 B，`binding` 为当前任务绑定，`inputs` 是已验证的产物引用数组。`workspace_dir` 由 C/D 服务端分配 |
| `AttemptResult` | `run_id, task_id, attempt_id, status, exit_code, duration_ms, error, artifacts, usage`。`status` 取 `SUCCEEDED/FAILED/TIMED_OUT/ABANDONED`，无法取得的退出码和用量显式为 `null`，失败必含 `error` |
| `ArtifactRef` | `artifact_id, run_id, task_id, attempt_id, deliverable_id, kind, filename, sha256, size_bytes, source_commit`。按照实际文件字节计算摘要。D 用 `source_commit` 锁定应用补丁的基线或构建所用提交 |

`artifacts` 是已登记的 `ArtifactRef` 数组。批准节点使用 `approval_record`，由运行服务产生并登记，执行实际批准动作的 API 见第 4 节。`base_commit` 指本次尝试的代码基线，集成任务消费来自同一 Run 和源提交的补丁，测试和构建使用 `source_revision` 产物指向的集成提交。

C、D 以 `attempt_id` 持久化脱敏回执。重复提交内容相同即复用首次结果，冲突或已失效尝试的回执记录诊断。产物在服务端限制目录中保存，写入关闭后计算摘要，E 提交元数据索引后才可作为下游输入或下载。

## 6. 事件与回放

C 与 E 共用存储入口 `append_events(run_id, expected_seq, events, command_receipt=None) -> RunSnapshot`。C 传带固定 `event_id` 的事件草稿，E 分配 `seq/recorded_at` 并应用投影。领取和实际派发之间以首次提交成功为界，重试读取已保存回执。产物登记入口 `register_artifact(run_id, task_id, attempt_id, deliverable_id, kind, local_path, source_commit) -> ArtifactRef` 先核对文件，`artifact.validated` 提交后对其他任务和下载开放。

- 现有 [RunEvent 1.0](../../contracts/run-event.schema.json) 信封继续使用。`run.created.payload` 保留 `plan_revision_id`、`plan_hash`、`profile_id`、`profile_version` 和 `tasks`。任务投影把 B 的 `stage` 映射为 `stage_id`，保留 `task_id`、`name` 和 `dependencies`。
- 真实 `run.created.payload` 增补 `mode`、`spec_revision_id`、`spec_hash`、`draft_id`、`review_id`、`binding_id`、`binding_hash`、`target_id`、`base_commit`、`profile_hash`、`max_agent_launches`。`RunSnapshot 1.0` 的严格结构延用，额外上下文由 `/context` 查询。
- C 产生任务和尝试事件，D 通过 C 返回产物与验证事实，E 是持久事件的写入口。状态迁移、命令结果与快照在同一事务内提交。E 分配每个 Run 的连续 `seq`，按 `event_id` 去重。
- 主路径记录 `run.created`、`task.ready`、`task.started`、`attempt.started`、尝试结果、`artifact.created/validated`、`task.succeeded/failed`、`approval.requested/granted/rejected` 和 Run 终态。成功尝试用 `attempt.finished` 且 `outcome=succeeded`，失败按 `attempt.failed/timed_out/abandoned` 映射。
- F 先读快照，再从当前游标读 SSE，事件 ID 沿用 `run_id:seq`。重连传 `Last-Event-ID` 或 `after_seq`，重复事件跳过，有缺口调用 `/events` 补齐或重新取快照。回放和复盘消费已保存事实。
