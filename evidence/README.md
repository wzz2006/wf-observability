# Evidence

本目录用于归档可复查的验收证据，建议每次验收生成独立目录：

```text
evidence/
└── YYYY-MM-DD_<scope>/
    ├── commands.txt
    ├── environment.json
    ├── test-output.txt
    ├── events.jsonl
    ├── report.json
    ├── report.md
    └── screenshots/
```

证据必须标明代码版本、配置版本、运行时间和是否使用真实模型/工具。缺少密钥或真实调用时应明确标记为 TEST，不能伪造 REAL 结果。
