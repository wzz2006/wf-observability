# FlowStudio Engineering Agent · Phase 1

Engineering Agent 已提供独立 CLI、统一执行循环、仓库工具、结构化事件和独立补丁验收。真实模型与 Docker 沙箱的端到端验收在当前主机阻塞。正式 Scheduler、ExecutionService、Journal、Artifact Registry 和跨仓协议继续使用现有路径。

## 运行与复现

在仓库根目录打开 PowerShell，使用 Python 3.11 或更新版本，并确保 Git 可由 `PATH` 找到。真实运行要求本地 Docker Desktop 的 Linux 引擎可用，以及一个已审阅并预先装入本机的 Python 3 镜像。CLI 使用本地 Docker 管道或 socket，要求完整 SHA-256 image ID，运行时使用 `--pull=never`。以下示例用已有的本地镜像标签查询实际 ID。

```powershell
docker info --format '{{.OSType}}'
$env:FLOWSTUDIO_CHECK_IMAGE = (docker image inspect python:3.12-slim --format '{{.Id}}').Trim()
python -B -m prototype.wf_observe.engineering_agent --help
```

通过自己的密钥管理方式向当前进程注入 `DEEPSEEK_API_KEY`。模型默认用 `deepseek-flash`，可设置 `FLOWSTUDIO_DEEPSEEK_MODEL` 或传入 `--model`。只向 DeepSeek 发送已授权任务上下文和必要的工具观察。连接固定官方 HTTPS 地址并禁止重定向。 [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [工具调用](https://api-docs.deepseek.com/guides/tool_calls/)

```powershell
$runParent = Join-Path $env:TEMP ('flowstudio-phase1-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $runParent | Out-Null
foreach ($case in 'A','B','C') {
    python -B -m prototype.wf_observe.engineering_agent --case $case --output-dir (Join-Path $runParent $case)
    Write-Output "Case $case exit $LASTEXITCODE"
}
```

正常启动后，输出目录内有 `events.jsonl` 和 `result.json`，通过独立验收后另有 `patch.diff`。启动前的阻塞写入 `result.json`。退出码 0 为成功，1 为执行失败或超时，2 为 CLI 参数或环境阻塞，130 为用户取消。Ctrl+C 设置取消信号，模型子进程和检查客户端由既有进程管理层回收，Docker 容器另外按名称清理并核查；隔离或回收结果不确定时返回环境阻塞。

### 自定义本地任务

使用 `--config` 指定由操作者提供的可信 JSON 任务文件，`--repo` 指向 Git 元数据和配置可信的本地目标仓库，`--base` 传完整 commit ID。目标源码通过 detached worktree 读取。输出与临时工作区均应位于目标仓库外。可选字段为 `project` 和 `inputs`，输入文字应以当前任务所需材料为限。

```json
{
  "goal": "Implement totals.subtotal",
  "acceptance": ["Return integer cents, including zero for empty input."],
  "project": "Small Python pricing module",
  "read_paths": ["README.md", "totals.py"],
  "write_paths": ["totals.py"],
  "checks": [
    {
      "check_id": "subtotal.cents",
      "description": "Subtotal is 3 cents for the selected positive and negative inputs.",
      "program": "import json\nfrom totals import subtotal\nprint(json.dumps(subtotal([4, -1])))",
      "expected": 3
    }
  ]
}
```

```powershell
$targetRepo = 'D:\work\pricing'
$baseline = (git -C $targetRepo rev-parse HEAD).Trim()
$out = Join-Path $env:TEMP ('flowstudio-job-' + [guid]::NewGuid().ToString('N'))
python -B -m prototype.wf_observe.engineering_agent --config .\engineering-task.json --repo $targetRepo --base $baseline --output-dir $out
```

所有路径为仓库内相对文件路径并使用 `/`。可写文件也可读；可写的新文件需要已有父目录。检查程序、输入和期望必须由操作者登记，不能由 Agent 或目标仓库替换。检查程序在隔离环境调用候选代码，输出一个 JSON 值，由宿主比对期望。没有通用 Shell 或任意命令入口。

## 代码与选型

Phase 0 两条离线方案均跑通。Phase 1 选择 Python 标准库和轻量自有 Loop，决策依据是现有进程、Worktree、补丁和预算边界可以直接共用，且 Pydantic AI 尚未表现出必须依赖的能力。模型接口独立，后续真实数据可支持替换。

| 文件 | 职责 |
| --- | --- |
| [contracts.py](../prototype/wf_observe/engineering_agent/contracts.py) | `AgentDefinition`、`AgentRequest`、`AgentResult`、`ModelProvider` 和 `ExecutionBudget`。身份与角色配置可复用同一内核。预算在请求前预留及在返回后结算，限制请求、工具、总 Token、墙钟和修复次数。 |
| [runtime.py](../prototype/wf_observe/engineering_agent/runtime.py) | 编排原生模型工具调用，并将结果反馈直到候选提交或停止。查看类工具按当前工作区版本检测重复，写工具跨版本检测相同修改。连续多个回合未写入则判定停滞。 |
| [session.py](../prototype/wf_observe/engineering_agent/session.py) | 每次执行独立 Session。ContextBuilder 固定系统指令、角色、任务、验收、项目与工具 schema，只追加最近的完整工具往返及最新失败证据。按需读取代码。 |
| [provider.py](../prototype/wf_observe/engineering_agent/provider.py)、[transport_worker.py](../prototype/wf_observe/engineering_agent/transport_worker.py) | DeepSeek 原生 tool calls、模型用量及 HTTP 错误；HTTP 请求由可取消的独立 Python 进程承载。模型密钥只进传输进程环境。 |
| [tools.py](../prototype/wf_observe/engineering_agent/tools.py)、[project.py](../prototype/wf_observe/engineering_agent/project.py) | 工具 JSON schema、服务端输入验证、角色权限和精确路径许可。读取拒绝路径穿越、重解析点、符号链接及硬链接，文本及输出有上限。 |
| [checks.py](../prototype/wf_observe/engineering_agent/checks.py) | 固定镜像的 Docker 检查。先跑隔离探针，核查 Linux、非 root、能力集、no-new-privileges、seccomp、只读挂载及仅回环网络。只挂载已授权快照，不挂 Git 元数据、用户目录、密钥或宿主 Docker socket。 |
| [coding_adapter.py](../prototype/wf_observe/execution/coding_adapter.py)、[workspace.py](../prototype/wf_observe/execution/workspace.py) | 共用原有 Git Worktree、进程回收、patch 生成和发布逻辑。原补丁验证增设精确文件名选项，旧执行器沿用原调用。 |
| [cases.py](../prototype/wf_observe/engineering_agent/cases.py)、[测试](../prototype/tests/test_engineering_agent.py) | 三个样例与注册验收，另有明确使用模型和检查器替身的自动化测试。 |

对外工具结果以 JSON 对象返回。探索结果带文件名、行号及截断标志。编辑工具返回路径和变更 revision，`apply_patch` 要求旧片段在当前文件中唯一匹配，`create_file` 独占创建，`git_diff` 返回实际补丁摘要。检查结果有 check ID、状态、真实退出码和结构化失败码。`inspect_failure` 返回最近失败证据。`submit_result` 只接受候选摘要，验证路径范围并生成真实 Git patch；随后将该 patch 重放在另一个固定基线工作区，执行全部独立注册检查，并核对原工作区的 patch 在检查期间保持一致。只有这条路径可发布带 SHA-256 的补丁，Agent 自测成功不影响宿主的验收判定。

### 依赖与来源

| 组件 | 实际用途及版本 | 许可 |
| --- | --- | --- |
| Python 标准库 | 运行、JSON、HTTP、临时目录和进程接口。开发测试主机为 Python 3.14.6，项目最低声明为 3.11。 | [PSF License](https://docs.python.org/3/license.html) |
| Git | 固定基线、Worktree、暂存索引、补丁导出与重放。通过现有 Git 封装调用本地程序，测试版本为 2.55.0.windows.5。 | [GPL-2.0](https://github.com/git/git/blob/master/COPYING) |
| Docker CLI 和 Linux 引擎 | 可选部署前置，执行可信登记的检查程序。本机缺失，实际版本和镜像 ID 留待部署验收。 | [Docker CLI](https://github.com/docker/cli/blob/master/LICENSE) · [Moby](https://github.com/moby/moby/blob/master/LICENSE) |
| jsonschema 4.26.0 | 已有 dev extra，用于仓库契约测试；Agent CLI 无需安装。 | [MIT](https://github.com/python-jsonschema/jsonschema/blob/main/COPYING) |

实现没有引入第三方 Agent 框架或上游源码。DSH 的 loop、上下文与工具生命周期，mini-SWE-agent 的短循环，OpenHands 的编辑边界和 Codex 的独立执行机制属于设计参考，固定源码版本与许可证见 [Phase 0 研究](../experiments/agent_phase0/RESEARCH.md)。

## 事件及后续接入

事件包含 `event_id`、会话内 `seq`、`agent_id/session_id/step_id`、时间、类型和结构化 `payload`，允许宿主传入 `run_id/task_id/attempt_id`。开始、上下文、模型、工具、授权拒绝、修改、检查、自测/独立验收、修复、取消及结束可通过 JSONL 对账。日志不写工具参数、模型自由文本、思维链或密钥。CLI 写本地文件；服务端可注入事件 sink，当前未引入数据库或 Sink 的默认外部投递。

下一阶段在现有 `ExecutionService._code` 加入原生适配入口，由冻结的本地后端配置选择。`AttemptRequest` 映射为 `AgentRequest` 并透传取消信号，可信绑定权威解析 read/write paths、checks 和 baseline。只有验证通过的 patch 候选交给 ArtifactRegistry。适配器把 `AgentResult` 映射为原 Attempt 状态及回执，Journal 可以按安全的批次追加 Agent 诊断，分配统一 Run 序列；会话序列保留在负载，以便重放和去重。旧 `coding.codex` 绑定与 CLI 继续作为过渡兼容入口，SSE、报告及旧快照接入前做单独回归。

## 验收证据

全量回归实际运行 94 项，全部通过，退出码 0，其中 19 项为新增 Agent 测试。新增测试使用可控模型和检查器替身，驱动真实 Git Worktree、文件修改、补丁导出和独立重放。它们验证正常多轮、参数/权限拒绝、外部越界改动、硬链接、失败反馈和修复、请求失败、预算耗尽、重复/停滞、取消、独立验收失败、事件相关性及容器启动参数。运行方法如下。

```powershell
python -B -m unittest -v prototype.tests.test_engineering_agent
python -m pip install -e ".[dev]"
python -B -m unittest discover -s prototype/tests -t . -q
```

真实案例从 CLI 分别启动，均在预检返回退出码 2。三次结果原文的公共字段为：

```json
{"status": "BLOCKED", "reason": "MISSING_DEEPSEEK_API_KEY", "blockers": ["MISSING_DEEPSEEK_API_KEY", "SANDBOX_DOCKER_NOT_FOUND", "SANDBOX_IMAGE_ID_REQUIRED"], "model_calls": 0, "checks_run": 0}
```

| 案例 | 目标与宿主验收 | 实际结果 |
| --- | --- | --- |
| A | 实现小型 Python 模块的 subtotal，检查空输入、迭代器及正负金额。 | `case=A`，预检阻塞，没有补丁或模型结果。 |
| B | 探索库存分页代码并修复末项丢失，检查单项页、页长和非正上限。 | `case=B`，预检阻塞，没有补丁或模型结果。 |
| C | 在首个模型回合之前用独立注册检查采集基线失败，修复空白项归一化，复验顺序与重复项。 | `case=C`，预检阻塞，基线还未在 Docker 中执行。 |

**已完成**是原生循环、九个工程工具、权限、结构化事件、独立验收、案例入口、自动化测试及下一阶段映射设计。**部分完成**是真实模型和容器代码路径已经实现，但仅验证了协议、启动参数和环境阻塞；真实网络用量统计、容器探针及 Docker Desktop 挂载行为仍需在配置机器上验收。**未完成**是三个案例的真实模型执行证据，以及后续的 ExecutionService 接线。当前 Token 请求预留使用保守字节估算，实际用量以 API 回执为准；如果服务端报告超额，已经发生的请求费用无法撤销。Phase 1 的检查是有限的 Python JSON oracle，验收覆盖取决于操作者登记的检查。暂未在可信环境开启任意工具 Shell 或执行不可信代码。
