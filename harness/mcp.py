"""harness/mcp.py — MCP 工具源的**内核协议**（零 SDK 依赖）。

## 为什么内核不 import mcp SDK

和 `LLMClient` 协议是同一个套路：

    harness/loop.py       只依赖 LLMClient 协议      → 单测可以用 FakeLLM，脱网可跑
    harness/tools.py      只认 ToolSpec
    harness/mcp.py        只认 MCPToolSource 协议    → SDK 适配放在 app/infra/

如果这里 `import mcp`，会出现三个具体问题：

1. **内核单测要装 SDK**：lupa/anyio/pywin32 一条链，`pip install -e .` 变重；
2. **换传输要改内核**：今天 stdio、明天 streamable HTTP，协议层不该知道；
3. **依赖方向反了**：内核被所有上层依赖，却不该依赖任何一个具体实现。

## 这个文件提供什么

    RemoteToolDef     远端工具的三要素（名字/描述/JSON Schema）
    MCPToolSource     列举 + 调用 + 关闭，三个方法
    exposed_tool_name 把远端名字规范成 OpenAI 允许的函数名

## 为什么名字要规范化（真实会 400）

MCP 对工具名没有字符集限制，社区常见 `server.tool` 这种带点号的命名。
但 OpenAI 兼容接口的 function name 必须匹配：

    ^[a-zA-Z0-9_-]{1,64}$

点号会让**整个请求** 400 —— 不是那一个工具失败，是这一轮对话全都发不出去。
所以客户端必须在注册时就把名字洗干净，并且保留一张
「暴露名 → 远端原名」的映射（映射存在 ToolSpec 的闭包里，见 register_remote）。

命名规则：`mcp__{alias}__{远端名}`，非法字符替换成 `_`。
如果远端名本身以 `{alias}.` 开头（很常见的 server.tool 约定），
先把这段前缀去掉，避免出现 `mcp__hr__hr_get_leave_balance` 这种重复。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .tools import ToolResult

# OpenAI function name 的上限。实测超过 64 字符直接 400。
MAX_TOOL_NAME = 64

# 允许的字符集：字母、数字、下划线、连字符。
_ILLEGAL = re.compile(r"[^A-Za-z0-9_-]")


# --------------------------------------------------------------------------- #
# 数据契约
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class RemoteToolDef:
    """一个远端工具的定义。

    字段和 MCP 的 `types.Tool` 一一对应，但不依赖 SDK ——
    SDK 的 Tool 对象在协议层被翻译成这个 dataclass。
    """
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MCPToolSource(Protocol):
    """一个 MCP server 连接。

    `alias` 是本地起的短名（如 "hr"），用于：
      1. 拼暴露名 `mcp__hr__xxx`；
      2. trace 里标 `tool_source=mcp:hr`，出问题知道是哪个 server。

    `call` 必须返回 ToolResult 而不是抛异常：
    远端连不上、工具报错、超时，都要收敛成一条可回喂模型的 observation。
    这是内核「工具失败不崩循环」的同一条纪律。
    """

    alias: str

    async def list_tools(self) -> list[RemoteToolDef]: ...

    async def call(self, tool: str, arguments: dict[str, Any]) -> ToolResult: ...

    async def aclose(self) -> None: ...


# --------------------------------------------------------------------------- #
# 命名
# --------------------------------------------------------------------------- #

def sanitize_component(text: str) -> str:
    """把任意字符串洗成 OpenAI 函数名允许的字符。"""
    return _ILLEGAL.sub("_", text)


def exposed_tool_name(alias: str, remote_name: str) -> str:
    """远端工具名 → 模型可见的函数名。

    规则（按顺序）：
      1. 去掉与 alias 重复的前缀：`hr.get_leave_balance` + alias=hr
         → `get_leave_balance`（否则暴露名里会出现两个 hr）；
      2. 非法字符（点号、斜杠、中文……）替换成 `_`；
      3. 拼接 `mcp__{alias}__{name}`；
      4. 超过 64 字符时截断，并拼 8 位哈希后缀保证唯一。

    第 4 步不能只用 `[:64]`：两个长名字前 64 位相同就会撞名，
    注册表会抛「工具名重复」，服务直接起不来。哈希后缀是廉价的兜底。
    """
    short = remote_name
    prefix = f"{alias}."
    if remote_name.startswith(prefix):
        short = remote_name[len(prefix):]

    base = f"mcp__{sanitize_component(alias)}__{sanitize_component(short)}"
    if len(base) <= MAX_TOOL_NAME:
        return base

    digest = hashlib.sha1(remote_name.encode("utf-8")).hexdigest()[:8]
    # 55 + 1 + 8 = 64
    return f"{base[:MAX_TOOL_NAME - 9]}_{digest}"
