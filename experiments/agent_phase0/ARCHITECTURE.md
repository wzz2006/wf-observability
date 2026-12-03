# 当前仓库审计与迁移设计

基线为 `wf-observability@c24bf83f2218cfe7bf2683af7fe3082bd5a973fb`。本阶段代码集中在独立实验目录。下列接口和事件属于后续设计。

## 现有执行链

A 签收凭证 → B 保存的规格、计划导出与执行绑定 → C/E 冻结 Run → Scheduler 按顺序领取就绪 Task → ExecutionService 派发 Attempt → 执行器产生候选产物 → ArtifactRegistry 验证 → Journal 提交事件和投影 → SSE、历史快照及复盘。A 的讨论流程仍负责头脑风暴、审查与签收，B 的 PM Agent 和 SE-lib 负责全局规划，FlowStudio 的局部工作流在一个 Attempt 内运行。跨仓传递版本 ID、摘要和 `correlation_id`。 [跨仓契约](../../docs/main-control/03-contracts.md)

| 文件 | 当前实现与接入点 |
| --- | --- |
| [sources.py](../../prototype/wf_observe/execution/sources.py) | `SourceResolver.resolve` 从配置地址读取 A 凭证、B 规格/计划/绑定并核对摘要和引用。检查任务、依赖、类型化输入、写路径、check ID、产物数量和额度。执行器字面量参与校验和 binding hash。后续把本地后端选择作为冻结的 Run 内部配置，跨仓绑定语义通过显式版本迁移。 |
| [scheduler.py](../../prototype/wf_observe/execution/scheduler.py) | `next_ready` 按 `ordered_task_ids` 和依赖成功状态挑任务；`resolve_inputs` 要求唯一的有效上游产物和共同基线；启动额度现按 `coding.codex` 计数。接入时保持全局就绪次序和额度语义。 |
| [service.py](../../prototype/wf_observe/execution/service.py) | `_prepare` 生成 AttemptRequest 并解析证据；`_launch` 先提交启动事件再派发；`_worker` 特判 coding 和注册的 delivery handler；受锁处理取消、晚到结果、产物与终态。`_recover` 将无回执的活动尝试标为中断，等待显式继续与重试。迁移在 coding 适配器入口处理，保留现有 D 回执形式及人类发布审批。 |
| [coding_adapter.py](../../prototype/wf_observe/execution/coding_adapter.py) | 解析绑定、分配 detached worktree，调用 Codex CLI 并从 JSONL 取用量；以临时 Git index 校验基线和允许文件、生成并检查 patch。现有已登记检查通过 Codex sandbox 启动，检查后再次比对 patch。迁移要拆出可复用 patch/检查流程与独立检查隔离器，单独验证 Windows 支持。 |
| [workspace.py](../../prototype/wf_observe/execution/workspace.py) | 给进程传受限环境；Windows 用 Job Object，POSIX 用进程组，按取消/超时收敛进程树；独立额度清理 worktree。进程树管理提供回收能力，文件、网络和凭据隔离由执行环境实施。 |
| [journal.py](../../prototype/wf_observe/execution/journal.py) | SQLite 事务以 `expected_seq` 校验快照，追加事件并投影，存储幂等回执；可从历史序列重建。适合增加同数据库内的 Agent 私有状态表和公开事件写入入口，接入前测试并发追加及旧快照回放。 |
| [artifacts.py](../../prototype/wf_observe/execution/artifacts.py) | 注册时验证生产者、基线、产物类型、路径及文件规则，复制计算 SHA-256；下载及消费前重新校验摘要。Agent 返回候选引用，ExecutionService 和 Registry 决定发布和下游可见性。 |
| [server.py](../../prototype/wf_observe/server.py)、[reducer.py](../../prototype/wf_observe/reducer.py) | SSE、历史查询和复盘读取 Run 的统一序列。新 Agent 事件先验证现有 reducer、报告和前端兼容性，再增加诊断展示。 |

## 统一 Agent Core

`ExecutionService → AttemptAdapter → AgentManager → AgentLoop ↔ ModelProvider`。Loop 从 Session 投影构造模型输入，收到工具请求后经预算与 ToolRegistry 执行，写入审计和观察。Manager 根据有限局部计划启动同一 Core 的子实例，收敛后由宿主执行注册检查、验证补丁与发布产物。

| 接口 | 输入 → 输出 | 状态归属 |
| --- | --- | --- |
| `Agent(spec, session_id)` | 冻结任务事实、工具策略、模型设置、预算引用 → 运行实例 | Agent 自身只持有不可变配置和 Session 身份。 |
| `AgentManager.run(request, cancel) -> AgentResult` | Attempt 上下文、冻结的本地后端、取消信号 → 结构化候选成果与归一化失败 | 注册实例与根生命周期，负责结束时等待子任务及清理。 |
| `AgentLoop.run(agent, cancel) -> AgentResult` | Session、上下文、Provider、Registry、预算 → 完成、失败、取消、超时 | 推理及工具步骤，维护每 Session 单写者，持久状态经 AgentSession。 |
| `AgentSession.append(events, expected_seq)`、`project(at_seq)` | 带身份的事件 → Session 状态及消息投影 | 会话状态，调用配对、快照与恢复游标。 |
| `ModelProvider.complete(request, deadline)` | 归一化消息、工具 Schema、输出限制 → 消息、工具调用、停止原因、用量 | 传输与协议细节，密钥只在 Provider 边界；官方接口版本进入配置。 |
| `ToolRegistry.invoke(call, grant, cancel)` | 工具名、形参、授权、workspace 句柄 → 结构化结果 | 参数校验、路径限制、幂等分类、执行回执；工具发现是声明式登记。 |
| `ContextBuilder.build(frozen, projection, limits)` | 冻结需求、验证过的输入引用、Session、窗口限制 → 有序模型请求 | 保存指令配置版本、来源摘要和上下文改写记录。按完整工具往返修剪历史，摘要保留权限与任务验收事实的引用。 |
| `Budget.reserve(limit)`、`settle(reservation, usage)` | 父级剩余额度、请求上限和可计量用量 → 预留令牌、失败或结算 | 使用 Attempt 级并发安全账目，子级只能预留剩余额度，截止时间向下继承。 |
| `SubagentManager.spawn(spec, parent, reservation)`、`join(handle)` | 子任务授权、父会话、预算片额 → 句柄与结构化结果 | 同一 Core，独立 Session；父子绑定一次提交，取消后等待清理。 |
| `AgentWorkflowEngine.execute(plan, context)` | 已验证的局部有界声明与 Attempt 上下文 → 合并后的证据与结果 | 维护节点顺序、状态和可重现的路由决定，协调 SubagentManager。 |

`AgentResult` 含状态、摘要、受限路径、检查证据引用、用量、错误和 Session ID。宿主验证工作区和 patch 后映射至原 `AttemptResult`。明确区分 `SUCCEEDED`（宿主检查和证据成立）、`FAILED`、`TIMED_OUT` 和 `ABANDONED`（取消或中断）。限额、授权拒绝、无效输出按原因生成稳定错误码，重试资格由宿主判定。

## 局部 Workflow 与 Subagent

| 模式 | 准入与执行 | 合并及停止 |
| --- | --- | --- |
| Single Agent | 默认，一个根 Session，逐步读取、修改、提交证据。 | 现有 Attempt 适配层验证并发布。 |
| Subagent Delegation | 同一 Attempt 内委派有类型的小任务。首版深度 1，子 Agent 默认只读，继承冻结基线并只接收必要上下文。 | 父级只读到有界摘要和证据引用。父取消传播并等待回收，迟到结果隔离。 |
| Parallel Workflow | 模型提出计划，宿主验证节点上限、读写范围与预算，再给独立 Session。例如并行只读测试分析和实现审阅。 | 按声明顺序收集合格结果。修复者持有唯一写权限；后续若支持并行写，只接受互斥路径与独立工作区，冲突直接失败。 |
| Sequential Workflow | 以类型化引用将一个节点成果交给后继节点，宿主针对失败按预设策略停止。 | 每条边对应已终结的节点和有效输出。 |
| Evaluation and Repair | 检查或评估返回 `pass / repairable / fail` 和证据。仅对明确可修复问题进入有次数上限的修复，重新检查。 | 最终成功由已登记工程检查与交付规则决定。预算耗尽、有副作用结果未知或修复上限触达即停止。 |

首版工作流描述包含 `workflow_id`、节点列表、角色、输入引用、`depends_on`、输出类型及有限的修复参数。每条边在开始前校验存在性和可达性，节点只能用已登记的角色与能力。模型可以提出增加本地节点，发布前由宿主校验 DAG、当前冻结 ID 和资源上限。Agent 不持有全局调度、审批或 Artifact 发布接口。并行验收需要覆盖子任务预算竞争和取消后资源收敛。整组首次建议上限为 2 个活跃子实例，默认仅按复杂度显式启用；数值在交付样例测量后调整并由配置冻结。

## 事件、权限与会话状态

- **写入边界**。公开诊断使用现有 RunEvent envelope，`run_id/task_id/attempt_id` 沿用当前记录，`session_id/parent_session_id/step/call_id/workflow_id/node_id` 按类型置于 payload，命名示例 `agent.session.started`、`agent.tool.started`、`agent.tool.finished`、`agent.workflow.node_finished`、`agent.session.finished`。`event_id` 持久化，用身份与回合产生稳定去重键。序号只由 Journal 分配。为避免流式 token 与 Run 操作游标冲突，首版将详细工具诊断留在 Agent 会话明细，仅在有界的阶段及 Attempt 边界批量写入 Run 序列。投影测试验证到达次序、游标重连和不含 Agent 事件的存量历史。
- **会话状态**。`CREATED → RUNNING → SUCCEEDED / FAILED / CANCELED / TIMED_OUT / INTERRUPTED`。Session 总是绑定一条 Attempt 及父 Session（根为空）。步骤可包含 `MODEL_PENDING / TOOL_PENDING / VERIFYING`，这些子状态不可改写 Run/Task。私有会话保存有序消息和调用回执、请求配置指纹、用量、检查点及截断标记，受保留期限与权限控制。SSE 只输出脱敏诊断。业务日志排除凭据、推理内容、完整命令输出和仓库全文。
- **崩溃与取消**。持久化工具意图和结果，按 `session_id + step + call_id` 去重；读请求可以重试，写工具如结果未知以独立检查判定并中断，首版重新创建 Attempt 与 worktree。取消先阻止新调度，再传递给模型和工作区，资源清理与宿主终态由同一个 Attempt 租约裁决。对射在终态之后的迟到回执做诊断，拒绝发布产物。
- **权限**。每次工具调用先校验工具 Schema、Attempt 租约、只读/可写路径、工作区句柄与期限。实际授权取服务端部署策略、冻结绑定、父权限和角色限制的交集；子级授权不可升级。路径同时检查词法和解析边界，对 reparse/symlink、越界、Git 元数据与敏感输入进行拒绝。检查命令只使用既有 `check_id`，在独立隔离器中运行。代码和工具返回视为非可信数据，不能更新策略或审批。首版允许隔离文件编辑与注册检查，无通用模型 shell。
- **预算**。Scheduler 继续计数全局编码 Attempt 启动；Agent 根预算按时间、请求、工具、子实例、输出量和 Token 限额管理。模型请求前预留最坏输出及输入估算，服务端回报后结算；传输超时保守保留未知费用。子实例先原子预留再派发，终态归还未用额度。Pydantic AI 如被选中，内部 UsageLimits 只能作为局部计数，产品统一账目拥有最终裁决权。

## 技术选型

| 方案 | 已验证 | 采用边界 |
| --- | --- | --- |
| 轻量自有 Loop | 在相同 fixture 完成编辑、工具事件、失败码、预算和取消，标准库可启动。直接 HTTP 适配有模拟请求和真实入口缺凭据证据。 | 作为下一阶段的基线。完整 Provider 背压、真实取消、异常恢复、会话、模型差异和用量结算需要补齐。 |
| Pydantic AI slim | FunctionModel 驱动相同 fixture，输出经 Schema 及宿主编辑验证；工具 wrapper 和历史可以观测，验证 request/tool 限额和取消协作。 | 可选 ModelProvider 或 Loop 实现。若实时对照显示结构化纠错或 Provider 管理收益，且 Journal、预算、取消与权限接入通过验收，可采用公开接口。 |
| OpenHands 工具/SDK | 完成源码审阅。 | 优先评估个别工具或独立算法；整套 Conversation 增加持久化、运行依赖与迁移成本。 |
| DSH、SuperAgent、Codex、mini-SWE-agent | 完成源码审阅。 | 复用设计和测试思路；Codex 旧路径仅供迁移和对照。 |

当前选用轻量 Loop 作为**可推进基线**，保留 Pydantic AI 的固定版本对照。由于两侧只完成离线比较，最终产品依赖选型待同模型、同任务和同权限下的真实实验。建议固定模型名、模型版本、温度、预算和样例，记录成功率、验证失败、耗时、Token、取消时延及审计覆盖，避免用单次离线耗时推导真实性能。

## 迁移路线与分工

| 阶段 | 可并行工作及汇合点 | 独立验收 |
| --- | --- | --- |
| Phase 0 研究与技术验证 | 独立实验目录保存源码研究、审计、对照与证据。 | 两种离线 Loop 对同一工作区规则、输出和事件通过测试。真实工具自主选择目前缺模型凭据，见 [证据](EVIDENCE.md)。 |
| Phase 1 基础产品边界 | Core/Provider 线完成真实模型双路线比较及接口；工程验证线拆分 patch 导出、已登记检查和隔离器；契约线实现私有 Session 原型与旧 Run/事件回归。三线按 AttemptRequest/Result 的固定样例汇合。 | 同模型多次执行、工具选择与检验结果留痕；在网络断开、超时取消、隔离配置缺失时有测试证据；Windows/POSIX 证明安全检查能力后才允许对应平台运行真实修改；生产接线路径尚未切换。 |
| Phase 2 兼容接入 | Executor 线新增 Native 适配器；平台线在 Run 创建时把 `backend=legacy_codex/native` 和配置指纹写入冻结记录；验收线对同一冻结输入做独立 Run 对比。 | 旧冻结记录缺 backend 时解释为 legacy；同一 Run 的重试沿用冻结后端；没有隐式失败回退或双执行。保持 A/B 的 binding hash 及对外 `coding.codex` 标识，确认 Native 回执可进入同一集成、测试、审批、构建链。 |
| Phase 3 局部编排 | 在稳定 Core 上分别实现子 Agent 生命周期、声明式 Workflow 和操作台观测，集中验收预算、权限及取消。 | 单 Agent 为默认；委派、并行、顺序和单次修复均有端到端样例。越界路径、循环图、超额、父取消和崩溃后迟到结果均被测试，计划 hash 和全局 DAG 一致。 |
| Phase 4 默认切换与退出兼容 | C/E 将新 Run 默认迁至 Native；A/B/C 协同发布支持 `coding.native` 的绑定版本，按已发布计划分别匹配旧、新名称及哈希；发布线验证零 CLI 环境。 | 在无 Codex CLI 的环境走完完整真实交付链并可回放。旧历史继续可读，退回兼容只用于明确选了 legacy 的新对照 Run。弃用期结束后移除生产默认依赖。 |

兼容期中的 `coding.codex` 是原绑定的标识，实际后端另存冻结配置和脱敏诊断。直到双方发布新版本才更改跨仓字段。已运行 Attempt 的 lease、产物基线和发布权限贯穿切换。以上路线在 Phase 0 结束后等待下一阶段指令。
