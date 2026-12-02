# Contracts

本目录用于放置跨模块共享契约，后续至少包括：

- `run-event.schema.json`
- `run-snapshot.schema.json`
- `workflow-profile.schema.json`
- `postmortem-report.schema.json`
- OpenAPI 生成配置和兼容性样例

契约变更规则：

1. 先提交 Schema 与正反例。
2. 再更新生成类型、服务端 DTO 和前端适配。
3. 新增字段默认保持可选，删除或改变语义必须升级版本。
4. 状态枚举和事件类型的变更需 A+D+E 共同 Review。
