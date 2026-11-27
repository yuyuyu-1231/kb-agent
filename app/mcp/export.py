"""app/mcp/export.py — ToolSpec/ToolResult 与 MCP 协议类型的转换。

## 为什么单独一个文件

转换逻辑不涉及 IO，也不涉及协议握手，是纯函数。
单独放的好处：可以脱离 MCP 连接直接单测，出问题一眼知道是"字段映射错了"
还是"传输层/生命周期错了"。

## 两种 schema 的差别（面试常问）

OpenAI function calling：

    {"type": "function",
     "function": {"name": ..., "description": ..., "parameters": {...}}}

MCP：

    types.Tool(name=..., description=..., inputSchema={...})

**字段是同一套 JSON Schema**，只是外面那层包装不同。
所以 `ToolRegistry` 生成的 `parameters` 可以原样复用 —— 不需要为 MCP
再写一遍工具定义。这是"一套定义、两种暴露"能成立的前提。

## 为什么不用 structuredContent

MCP 1.x 支持 `structuredContent` + `outputSchema`，看起来更"类型安全"。
但：

1. 我们的工具返回值是**给模型读的自然语言/JSON 文本**，不是机器契约；
2. 一旦声明 outputSchema，server 会校验，某个工具返回形状变了就会报错，
   收益（客户端拿结构化数据）在本项目的消费方（Claude Desktop / Cursor）
   身上并不存在。

所以只返回 TextContent，和 OpenAI 的 `role=tool` 消息保持同一份内容。
"""

from __future__ import annotations

import mcp.types as types

from harness.tools import ToolResult, ToolSpec


def to_mcp_tool(spec: ToolSpec) -> types.Tool:
    """把一个 ToolSpec 翻译成 MCP 的 tools/list 条目。

    description 为空时退回工具名：MCP 的 description 是客户端展示给
    **人**看的（比如 Claude Desktop 的工具列表），给个空串会显示成空白项。
    """
    return types.Tool(
        name=spec.name,
        description=spec.description or spec.name,
        inputSchema=spec.parameters or {"type": "object", "properties": {}},
    )


def to_mcp_result(result: ToolResult) -> types.CallToolResult:
    """把 ToolResult 翻译成 MCP 的 tools/call 返回。

    两个协议的错误语义要对齐：

        OpenAI：工具失败也写一条 role=tool 消息，模型下一轮自己修正
        MCP   ：isError=True + content 里仍然是可读的错误文本

    两者共同点：**错误不是异常，是 observation**。
    区别只在 isError 这个标志位 —— 它是给 host（而不是模型）看的，
    host 可以据此做重试/降级/告警，模型看到的还是同一段文本。
    """
    return types.CallToolResult(
        content=[
            types.TextContent(type="text", text=result.to_message_content()),
        ],
        isError=not result.ok,
    )
