# 同类案例调研与架构判断

调研日期为 2026-12-03。选择与本组交付直接相关的机制，逐项对应到后面的接口和验收。

## 同类项目如何解决问题

| 参考项目 | 官方实现中的机制 | 本项目采用的做法 | 来源 |
| --- | --- | --- | --- |
| GitHub Spec Kit | 将规格、技术计划、任务和实现作为连续的产物，可检查需求遗漏、任务依赖和产物间的一致性 | 以已签收规格和已保存计划作为真实运行输入。开发任务保留需求关联，复盘能回到对应需求和验收条件 | [Agentic SDD](https://github.github.com/spec-kit/reference/agentic-sdd.html) |
| LangGraph | 持久化检查点可以恢复运行，人工中断需要携带可恢复的状态，恢复时需要处理重复副作用 | 审批、暂停和重试都写成持久记录。执行外部进程前先记录尝试，服务重启后按尝试结果核对，再决定是否重试 | [Persistence](https://docs.langchain.com/oss/python/langgraph/persistence) · [Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) |
| OpenHands Software Agent SDK | Coding Agent 的工具、会话、工作目录和事件都有明确接口 | 将编程 Agent 放在执行适配器后。每次尝试获得独立工作目录、任务说明与验收条件，交回经程序校验的补丁和日志摘要 | [Workspace](https://docs.openhands.dev/sdk/api-reference/openhands.sdk.workspace) · [Events](https://docs.openhands.dev/sdk/api-reference/openhands.sdk.event) |
| GitHub Actions | 任务用 `needs` 表达依赖，构建和测试成果通过 Artifact 在工作间传递，下载可核对摘要 | 任务依赖来自冻结计划，代码补丁、测试报告和 EXE 通过产物 ID、生产任务和 SHA-256 交接。集成等待两个开发分支都完成 | [Jobs 依赖](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idneeds) · [Workflow Artifacts](https://docs.github.com/en/actions/tutorials/store-and-share-data) |
| OpenTelemetry | 执行单元可用 Span 标识，上下游操作可通过关联标识与 Span Links 连接 | 用同一个 `correlation_id` 串联讨论、计划和运行，用 `run_id/task_id/attempt_id` 定位尝试。需要接入外部追踪时，可在现有事件中使用 `trace_id/span_id` | [Traces](https://opentelemetry.io/docs/concepts/signals/traces/) · [Context Propagation](https://opentelemetry.io/docs/concepts/context-propagation/) |

编程执行适配的首个候选为 Codex CLI。本机 `codex-cli 0.148.0` 的帮助包含 `exec --json`、`--cd`、`--sandbox` 和 `--ephemeral`。这些参数提供了机器可读输出和独立执行入口，真实写文件、权限和结果回收由 C 的小样验证。Windows EXE 构建拟在同平台使用 PyInstaller，由 D 在目标机器上验证导出与运行。[Codex 非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode) · [PyInstaller 工作方式](https://pyinstaller.org/en/stable/operating-mode.html)

## 仓库基线

| 仓库 | 已有能力 | 本轮重点 |
| --- | --- | --- |
| 作业一 `muti-agent-discussion@b4d2b33` | 需求讨论、独立评审、签收和导出。签收记录具备草稿、评审、时间和正文摘要 | 暴露可按草稿查询的签收凭证，保留需求与讨论来源关系。[交接模块](https://github.com/cocoliler/muti-agent-discussion/tree/b4d2b33/spec_handoff) |
| 作业二 `SE-lib@1ff5a3b` | 规格版本、任务规划、依赖校验、计划版本和计划包导出 | 为冻结计划补执行绑定，包括执行器、改动范围和产物。现有 `Task` 是严格结构，可用独立对象按 `task_id` 对应。[计划契约](https://github.com/cocoliler/SE-lib/blob/1ff5a3b/tech/flowstudio_contracts/workflow.py) · [任务契约](https://github.com/cocoliler/SE-lib/blob/1ff5a3b/tech/flowstudio_contracts/tasks.py) |
| 作业三 `wf-observability@427f1c4` | 事件、快照、SSE、画布、人工操作和复盘。现有 `SimulationManager` 读取预设任务图并生成演示计划号 | 复用观测界面、事件信封与回放，新增读取真实计划的入口和执行器，补齐代码回执、集成和交付。[原型服务](../../prototype/README.md) · [运行实现](../../prototype/wf_observe/runtime.py) |

## 架构判断

原型的可观测方向符合老师的要求，事件账本、实时画布和复盘值得延续。旧文档建议把执行和观测集中到 `SE-lib`。这条路线能共用一套服务入口，但当前事件、回放、交互已经在作业三仓库具备独立实现，迁移期间会增加接口和状态的双重维护。

本轮把 **任务规划留在 `SE-lib`，真实运行和观测放在 `wf-observability`**。三仓通过已有规格与计划 API 以及补充的执行契约串起来，统一工作台用同一项目链路呈现三个阶段。发布入口后续可以合并，跨仓标识和产物约定在本轮先对齐。[总体架构](02-architecture.md) · [公共接口](03-contracts.md)
