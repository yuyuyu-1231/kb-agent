"""app/mcp — MCP（Model Context Protocol）协议适配层。

这一层只做一件事：**把已有的 ToolRegistry 换一种协议暴露**。

    app/tools/*.py        业务能力 → ToolSpec（本地函数 + 自动生成的 JSON Schema）
    harness/tools.py      执行与错误收敛（ToolResult）
    app/mcp/server.py     ToolSpec → MCP tools/list + tools/call（stdio）

不在这里写检索、不在这里写工单 —— 删掉这个包，业务功能应该一行都不少。
"""
