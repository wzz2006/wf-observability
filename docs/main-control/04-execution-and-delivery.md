# Agent 执行与软件集成设计

本文供 C 和 D 联调。**C 负责把任务做成可信的代码变更，D 负责把多个变更组装并验证为可运行软件。** 统一使用 [AttemptRequest、AttemptResult 和 ArtifactRef](03-contracts.md#5-cd-执行接口与产物)。

## 1. 目标项目与执行顺序

桌面待办使用 Windows 上的 Python 3.12、Tkinter 和 SQLite。D 准备一个独立 Git 目标项目，基线含入口、接口及测试骨架。注册名为 `desktop-todo`，启动前由操作者登记可校验的基线提交。平台的运行目录、目标项目和各次尝试的工作目录各自独立。

```mermaid
flowchart LR
    B["固定目标项目基线"] --> S["T01 存储开发"]
    B --> U["T02 界面开发"]
    S --> I["T03 集成两个补丁"]
    U --> I
    I --> T["T04 集成测试"]
    T --> A["T05 人工审批"]
    A --> P["T06 Windows 构建与启动检查"]
```

D 在基线提供待办对象 `TodoItem`，字段为 `id: int`、`title: str` 和 `done: bool`。构造 `TodoStore(db_path)` 时传入数据库文件，`add(title: str) -> TodoItem` 返回新条目，`list_items() -> list[TodoItem]` 按创建顺序给出列表，`set_done(item_id: int, done: bool) -> TodoItem | None` 更新条目或报告对应 ID 不存在。界面接受传入的 `TodoStore`，界面独立测试可以用内存替身。

T01 修改 `todo/store.py` 和 `tests/test_store.py`，T02 修改 `todo/ui.py` 和 `tests/test_ui.py`。应用入口 `main.py` 及上述对象定义由 D 的基线提供，B 使用以上文件范围生成绑定。集成测试使用临时数据库，启动检查使用隔离的数据目录。用户日常启动的数据库位置由目标软件明确记录。

## 2. C 开发执行

1. **派发前。** 校验签收、计划、执行绑定、基线和 DAG，校验进程并发及单任务预算。满足依赖和文件范围的任务进入 `READY`。持久化状态迁移和 `attempt_id` 后，分配该次尝试的 Git worktree。
2. **执行中。** 用受控身份和 Git worktree 启动 Codex CLI。实际进程使用白名单参数、指定工作目录和可写范围，日志只采集进展和结构化事件摘要。CLI 实际退出、变更差异和独立验证共同构成结果。
3. **校验变更。** C 从自己的 Git 操作读取 diff，检查新文件、删除、重命名的两侧及最终相对路径，验证实际变更都落在 `write_paths` 内。用绑定里的 `check_ids` 执行独立验证，通过后输出可应用的补丁。无有效变更、验证失败或超出范围均形成带原因的失败回执。
4. **保存回执。** 输出记录绑定 `attempt_id`、提交基线、补丁摘要、退出码和测试证据，登记通过的补丁再完成任务。原始 stdout、命令中的密钥和完整提示在出工作区前过滤，仅保存可公开到课堂验收的摘要与证据。
5. **失败、超时和中断。** 执行器用 `attempt_id` 记录启动和退出，超时或取消时回收整个进程树。收到旧尝试的迟到结果记入诊断。服务重启后只确认具有完整回执和摘要的结果，状态不明的尝试中断并等待操作。新尝试从核对过的输入启动。

`MOCK` 适配器使用相同绑定、回执和状态迁移，提供确定的成功、失败与超时结果。`REAL` 先验证一个任务能够修改文件、通过测试并产生有效补丁，再跑双任务。Codex CLI 的本地沙箱或受控运行环境必须通过工作区写入范围试验。沙箱或登录失败时记录明确诊断，真实验收等待环境就绪。

### 预算与错误

| 情况 | 回执或运行结果 |
| --- | --- |
| 目标目录或依赖产物不存在、基线不一致 | `MISSING_INPUT` 或 `BASE_MISMATCH` |
| 运行超时、模型暂不可用 | `HOST_TIMEOUT` 或 `PROVIDER_UNAVAILABLE`，通过预算检查后可重试 |
| 宿主中断且尝试结果无法核对 | `WORKSPACE_INTERRUPTED`，恢复后由用户决定重试 |
| 改动越界、缺少有效改动或独立测试失败 | `WRITE_SCOPE_VIOLATION`、`NO_CHANGES` 或 `TEST_FAILED` |
| 单任务达到两次尝试或真实 Run 达到三次 Coding Agent 启动 | `BUDGET_EXCEEDED`，记录已有结果和剩余待处理任务 |

真实启动额度在派发前占用。并发进程最多两个。可恢复的任务失败在有预算时保持等待重试，非可恢复失败或次数用尽会阻断下游并结束 Run。首轮开发尝试默认 10 分钟，集成与测试各 5 分钟，打包与启动检查合计 10 分钟。运行记录保留真实启动次数和服务端可取得的用量，未知用量记为 `null`。

## 3. D 集成、测试与打包

| 任务 | 输入 | 验证和输出 |
| --- | --- | --- |
| T03 集成 | 同一次 Run 的 `storage-patch`、`ui-patch`，两者基线及摘要均已验证 | 在固定基线的集成工作区按 `T01 → T02` 应用补丁，产生一笔集成提交。校验文件范围与补丁结果，冲突返回 `MERGE_CONFLICT`，保留原补丁。发布 `integrated-source` |
| T04 测试 | `integrated-source` 提供的集成提交 | 在该提交的干净工作区运行自动化回归。覆盖新增待办、标记完成、持久化和界面入口。测试报告记录通过数、失败数、退出码和提交；发布 `integration-tests` |
| T05 审批 | `integrated-source`、`integration-tests` | C/E 创建审批，用户审核提交和测试证据，批准后发布 `build-approval`。驳回生成记录并终止本次运行 |
| T06 构建 | 集成提交、通过的测试报告和相同提交的审批 | 在 Windows 从该提交构建，检查 EXE 实际启动并生成 `windows-exe` 和 `delivery-manifest`。若提交发生变化，旧测试与审批凭证失效 |

D 使用固定的命令注册表映射 Profile、执行器和验证 ID。命令以参数数组传入进程，工作路径由服务端解析。集成过程对目标运行的集成工作区独占。同一次运行的测试、审批、构建引用同一提交。构建输出以临时目录写入和校验，成功后发布，部分完成的文件保留为诊断材料。

### 首轮命令注册

| 执行项 | 目标工作目录下的命令 |
| --- | --- |
| `todo.storage-tests` | `python -m unittest discover -s tests -p test_store.py` |
| `todo.ui-tests` | `python -m unittest discover -s tests -p test_ui.py` |
| T04 回归 | `python -m unittest discover -s tests -v` |
| T06 打包 | `python -m PyInstaller --noconfirm --clean --onefile --windowed --name DesktopTodo main.py` |

D 在首次验证通过后记录实际 Python 和 PyInstaller 版本，并在目标项目提供可复现的依赖安装步骤。构建时使用该次尝试的输出目录，归档 `DesktopTodo.exe`、退出码、构建日志和启动结果。

## 4. 交付清单

`DeliveryManifest 1.0` 记录 `run_id`、`correlation_id`、`spec_revision_id`、`plan_revision_id`、`binding_id`、`source_commit`、`profile_id/profile_version`、构建工具版本和构建时间。通过的测试与批准分别记录 `test_report_artifact_id` 和 `approval_artifact_id`。交付文件用 `ArtifactRef` 记录文件摘要及运行节点。无需审批的轻量验证 Profile 将 `approval_artifact_id` 写为 `null`，报告标明流程策略和模拟结果。

可运行的 EXE、测试输出、构建日志和交付清单都进入[验收证据](06-acceptance.md#证据归档)。软件发布由小组评审确认产物和来源材料。
