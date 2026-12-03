# Phase 0 实验记录

Windows，Python 3.14.6，仓库基线 `c24bf83`。框架对照使用 PyPI 的 `pydantic-ai-slim==2.78.0`。对照代码使用 FunctionModel，轻量测试使用本地 mock provider 或虚构 HTTP 响应。

## 离线对照

在本目录运行 `python -B -m unittest -v`，13 项通过，退出码 0。

| 实验组 | 结果 |
| --- | --- |
| 轻量 Loop，7 项 | 结构化结果、有序配对的工具事件、请求上限、批次预检、重复调用 ID、拒绝越界/只读文件写入/无证据结束、截止时间和取消通过。 |
| DeepSeek HTTP 边界，2 项 | 验证模拟 HTTP 请求的 URL、模型、凭据头、工具 schema 与 `tool_choice=auto`，以及凭据缺失时的失败。 |
| Pydantic AI，4 项 | 同一临时样例编辑与验证通过；用工具 wrapper 采集 4 组开始/结束事件，从模型消息轨迹提取 5 个调用 ID（含结构化输出）；请求额度、工具额度和协作式取消通过。 |

轻量路径 `python -B lab.py scripted` 退出码 0。该次运行日志依次观察 `list_files`、`search_code`、`read_file`、`replace_text`、`finish`，每次都有 start/finish 事件。终态原文如下。

```json
{"type": "run.finished", "status": "SUCCEEDED", "error": null, "result": {"summary": "Updated and verified the greeting.", "changed_files": ["greeting.py"], "verified": true}, "requests": 5, "tool_calls": 5}
```

这里两个框架的计数口径不同。轻量 Loop 把 `finish` 与普通工具统一计为 5 次，Pydantic AI 由输出工具完成第五个模型调用，业务工具执行 Wrapper 记录前 4 次。两侧使用相同修改内容和独立的宿主验证。

## 真实模型与失败证据

执行 `python -B lab.py deepseek`，退出码 2。环境中没有 `DEEPSEEK_API_KEY`。阻塞发生在发请求之前。

```json
{"type": "run.blocked", "error": "MISSING_DEEPSEEK_API_KEY"}
```

因此真实模型自主选择工具、远端工具轮转、用量及实测取消时延待配置模型后验证。当前取消测试覆盖等待在协作式 Provider 的 asyncio 任务；轻量 HTTP 使用 `asyncio.to_thread` 和 socket 操作超时，取消会停止 Loop 消费结果；工作线程中的 I/O 需自行退出。真实部署须采用可取消的异步传输或等效的可控机制。结构化成功只验证样例文件文本，本阶段没有运行不可信代码。

初次依赖下载在受限网络收到 Windows 10013，随后经批准安装到临时目录。默认沙箱测试对临时包的导入遇到 `ImportError: cannot import name 'BaseModel' from 'pydantic' (unknown location)`，经批准读取同一临时包目录后通过。上述失败均保留可识别原因。

## 仓库回归

从仓库根目录运行 `python -B -m unittest discover -s prototype/tests -t . -q`，首次共 70 项，68 项通过、2 项因缺少可选的 JSON Schema 依赖而跳过。在临时目录安装仓库声明的 jsonschema（实际版本 4.26.0）后重跑，75 项全部通过，退出码 0。未搭建 A/B 外部服务或真实 delivery runner 来做跨仓联调。正式路径、根依赖与跨仓契约文件未改动。校验了研究报告的 69 个固定提交源码链接及本目录的 Markdown 相对链接。
