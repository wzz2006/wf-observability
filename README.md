# 课堂作业 3：FlowStudio 工作流可观测框架

方案版本：v0.1（2026-11-30）

实现状态：可独立运行的模拟原型，包含事件持久化、实时观测、执行交互和事后复盘。

本目录用于组织课堂作业 3 的方案、执行契约、原型样例、联调记录和验收证据。主实现采用增量扩展，不复制或重写已有两套应用。

## 一句话方案

把已有的两段能力串成一条可追溯链路：

`多 Agent 讨论签收 Design Spec -> PM 任务规划 -> 确定性编排 -> 实际 Run -> 实时观测与人工干预 -> 事后复盘 -> 流程配置优化`

执行侧采用“不可变事件账本 + 可查询状态快照 + SSE 增量推送”。实时监控、断线恢复、执行交互和事后复盘共用同一份观测事实，避免维护三套互相对不上的数据。

## 现有基础与复用方式

| 已有成果 | 可复用能力 | 作业 3 中的定位 |
|---|---|---|
| `muti-agent-discussion-main` | 多角色讨论、规格草稿与评审、签收、`DesignSpecContent` 导出 | 工作流上游：从想法生成可签收设计规格 |
| `SE-lib-main` | SpecRevision、PM Agent、任务拆分、依赖校验、并行批次、React Flow 画布 | 工作流中游：生成不可变 PlanRevision 并展示计划 |
| 两套应用现有 SQLite/FastAPI/React 技术栈 | 本地可运行、事务、幂等、增量轮询、版本冲突处理 | 工作流下游：扩展 Run、Event、Artifact、审批与观测界面 |

作业 3 本轮架构由 [主控设计 v0.2](docs/main-control/README.md) 约定。`SE-lib` 负责规划和冻结计划，`wf-observability` 负责真实运行、软件集成与观测工作台，讨论工作台通过签收规格和凭证衔接。以下 v0.1 文档记录现有原型的设计。

## 方案文档

- [总体方案](docs/SOLUTION.md)：目标、架构、界面、集成策略和边界。
- [观测数据与执行契约](docs/OBSERVATION_MODEL.md)：实体、事件、状态、恢复、追溯和隐私规则。
- [三周路线与分工](docs/ROADMAP_AND_TEAM.md)：里程碑、负责人、依赖、验收场景和协作机制。

## 当前原型

第一步已交付：

- [Event Schema](contracts/run-event.schema.json) 与 [Snapshot Schema](contracts/run-snapshot.schema.json)。
- 两套 [Workflow Profile](contracts/examples/workflow-profile.lightweight-service-v1.json)。
- 三阶段、四任务、29 条事件的可重放 Run。
- 支持 `--at-seq`、重复事件幂等、断号拒绝和快照投影的 Python CLI。
- 可运行的本地 Web 工作台：运行列表、实时流程画布、节点检查器、时间线、历史回放和复盘。
- 正常完成、失败重试、人工审批三种场景，以及暂停、恢复、取消、重试和审批交互。

一键启动：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start.ps1 -OpenBrowser
```

默认地址：<http://127.0.0.1:8000>。详细说明见 [原型说明](prototype/README.md)。

## 目录约定

```text
classwork-3-wf-observability/
├── README.md
├── docs/                 # 方案、契约说明、评审记录
│   └── main-control/     # v0.2 主控架构、公共接口与模块任务
├── contracts/            # 跨模块 JSON Schema、OpenAPI 草案和示例
├── cases/                # 演示项目与端到端验收输入
├── prototype/            # 联调脚本、原型说明，不复制现有应用
└── evidence/             # 测试报告、截图、运行记录和复盘报告
```

## 本阶段结论

1. 首版必须打通一个真实纵向切片，不先铺开所有高级能力。
2. 实际执行从受限、可审计的工具适配器开始，不直接开放任意 Shell。
3. 运行事件与服务端状态在同一事务中提交，前端不得自行推断终态。
4. 人工审批、取消、重试和恢复都记录为事件，均可在复盘中重现。
5. “重放”只重建视图和状态，不重新产生副作用；重新执行必须显式创建新 Run。
6. 流程定制先做声明式 Workflow Profile，不在首版引入任意脚本插件。

## v0.1 联调设计案例

v0.1 以“会议室预约”说明联调闭环。v0.2 的真实交付以 [桌面待办](docs/main-control/06-acceptance.md) 验收。

会议室预约的原设计步骤：

1. 讨论工作台生成并签收 Design Spec。
2. FlowStudio 导入规格，生成任务计划和 PlanRevision。
3. 从冻结的 PlanRevision 创建 Run。
4. 执行一个含并行分支、一次失败重试和一次人工确认的流程。
5. 在画布上实时观察状态，在详情页查看 Attempt、日志和 Artifact。
6. 断线后按游标补齐事件，重启后恢复运行和界面。
7. 生成事后复盘报告，比较计划与实际的耗时、重试、瓶颈和人工介入。

该闭环跑通后，再接入第二个项目类型的配置，证明 Workflow Profile 不是为单一案例硬编码。
