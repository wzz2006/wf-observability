# Contracts

本目录保存跨模块共享契约和可重放示例。

## v0.1 契约

| 文件 | 用途 |
|---|---|
| `run-event.schema.json` | Run 事件信封、actor、关联 ID 和游标 |
| `run-snapshot.schema.json` | 服务端权威快照、任务/尝试/工具/审批/产物及可执行动作 |
| `workflow-profile.schema.json` | 项目类型的声明式阶段、角色、执行和审批策略 |
| `postmortem-report.schema.json` | 基于事件范围生成的事后复盘报告 |

示例位于 `examples/`：

- `run-events.jsonl`：含两个并行校验任务的 29 条固定事件。
- `run-snapshot.json`：由事件重放生成的快照。
- 两套 Workflow Profile 与一份复盘报告。

## 当前约束

1. 同一 Run 的 `seq` 从 1 连续递增。
2. `event_id` 是幂等键；重复事件在重放时跳过。
3. `run.created` 冻结 PlanRevision、Plan Hash、Profile 与任务 DAG。
4. Run 事件是终态的唯一依据，不能因为所有任务成功而由前端推断成功。
5. 未知事件类型保留给未来扩展，当前重放器记录数量但不修改核心状态。
6. 新增字段默认保持可选，删除或改变语义必须升级契约版本。

## 验证

从仓库根目录执行：

```powershell
python -m unittest discover -s prototype/tests -v
```

如需运行完整的 Draft 2020-12 契约一致性校验：

```powershell
python -m pip install -e ".[dev]"
python -m unittest discover -s prototype/tests -v
```
