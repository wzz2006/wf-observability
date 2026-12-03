# FlowStudio Agent · Phase 0

本目录提供独立的技术研究与最小实验。轻量 Loop 调用配置的 DeepSeek Chat Completions API，也可用本地确定性模型替身运行。Pydantic AI 对照使用相同的工具处理器和样例，并由 FunctionModel 驱动。两种路径都只处理自行生成的临时样例。

| 交付 | 文件 |
| --- | --- |
| 六个项目源码与测试研究、可复用组件及许可证 | [RESEARCH.md](RESEARCH.md) |
| 当前仓库审计、目标接口、局部工作流、选型与分阶段迁移 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 实际测试与阻塞证据 | [EVIDENCE.md](EVIDENCE.md) |
| 最小 Agent、协议模拟与框架对照 | [lab.py](lab.py) · [test_lab.py](test_lab.py) · [test_pydantic_loop.py](test_pydantic_loop.py) |

## 运行

从本目录执行，使用 Python 3.11 或以上。轻量路径使用标准库。

```powershell
python -B lab.py scripted
python -B -m unittest -v test_lab
```

Pydantic AI 对照可安装在单独虚拟环境中。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-compare.txt
.\.venv\Scripts\python.exe -B -m unittest -v
```

真实模型入口从环境读取 `DEEPSEEK_API_KEY`，请通过现有密钥管理方式注入。可通过 `FLOWSTUDIO_DEEPSEEK_MODEL` 覆盖默认 `deepseek-flash`。

```powershell
python -B lab.py deepseek
```

真实入口让模型通过 `tool_choice=auto` 选工具。模型读取、搜索和修改的对象来自每次生成的两份小文件，只有 `greeting.py` 可以写。工具事件以 JSONL 输出，宿主验证指定文件内容后签发结构化结果。实验不运行模型生成的代码，也不加载真实仓库文件。退出时销毁 workspace，结果与工具事件仍可通过标准输出采集。

[DeepSeek 工具调用协议](https://api-docs.deepseek.com/guides/tool_calls/) · [官方模型标识](https://api-docs.deepseek.com/quick_start/pricing/)
