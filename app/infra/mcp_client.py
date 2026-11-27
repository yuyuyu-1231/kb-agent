"""app/infra/mcp_client.py — MCP 工具源的 SDK 适配层（stdio 传输）。

## 分层位置

    harness/mcp.py          MCPToolSource 协议（零 SDK 依赖，可脱网单测）
    app/infra/mcp_client.py 只做「SDK 对象 → 协议对象」的翻译
    app/mcp/bind.py         把 source.list_tools() 批量注册进 ToolRegistry

和 `app/infra/llm.py` 的位置完全对称：

    harness/loop.py 只认 LLMClient 协议   ←  app/infra/llm.py 适配 openai SDK
    harness/mcp.py  只认 MCPToolSource    ←  本文件适配 mcp SDK

## 生命周期为什么由调用方管

`stdio_client` 和 `ClientSession` 都是 async context manager，一进一出
对应「起子进程 / 杀子进程」。这个生命周期必须和 FastAPI 的 lifespan 对齐：

    with AsyncExitStack() as stack:
        source = await stack.enter_async_context(stdio_tool_source("hr", ...))
        ...
    # 退出时子进程被回收

所以 `StdioMCPToolSource.aclose()` 是空实现 —— 关闭由 context manager 负责。
让它自己 close 会出现「谁先关」的竞态：session 关两次、子进程已死又去 kill。

## 错误策略

远端工具失败 → ToolResult(ok=False)，**不抛异常**：

    list_tools 失败  → 抛（启动期，应该让 /health 看到；连不上就不该假装挂上了）
    call 失败        → 收敛成 ToolResult（运行期，模型应该看到"这个工具挂了"并换路）

这和内核的纪律一致：启动期 fail-fast，运行期 fail-soft。
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, AsyncIterator

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from harness.mcp import MCPToolSource, RemoteToolDef
from harness.tools import ToolResult


class StdioMCPToolSource:
    """一个已连接的 stdio MCP server。

    只持有一个 ClientSession 的引用，不负责连接/断开 —— 生命周期在上层。
    """

    def __init__(
        self,
        alias: str,
        session: ClientSession,
        *,
        timeout: float = 30.0,
    ) -> None:
        self.alias = alias
        self._session = session
        self._timeout = timeout

    # ---------------------------------------------------------------- 列举

    async def list_tools(self) -> list[RemoteToolDef]:
        """拉工具清单。失败就抛 —— 启动期不该假装挂上了。"""
        result = await self._session.list_tools()
        return [
            RemoteToolDef(
                name=tool.name,
                description=tool.description or "",
                # MCP 的 inputSchema 就是 JSON Schema，原样透传。
                # 不在这里做 OpenAI 的包装：包装发生在 ToolRegistry.schemas()，
                # 这一层只负责协议到协议的搬运。
                parameters=tool.inputSchema or {"type": "object", "properties": {}},
            )
            for tool in result.tools
        ]

    # ---------------------------------------------------------------- 调用

    async def call(self, tool: str, arguments: dict[str, Any]) -> ToolResult:
        """执行一次远端工具。所有失败都收敛成 ToolResult。"""
        started = time.perf_counter()

        def elapsed_ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        try:
            result = await self._session.call_tool(
                tool,
                arguments or {},
                # 和内核的 spec.timeout 对齐：让 MCP 层先给出可读的超时错误，
                # 而不是让内核直接 cancel 掉协程（那样拿不到服务端上下文）。
                read_timeout_seconds=timedelta(seconds=self._timeout),
            )
        except Exception as exc:  # noqa: BLE001 - 断连/超时/协议错都算工具失败
            return ToolResult(
                ok=False,
                error=(
                    f"MCP 调用失败（{self.alias}.{tool}）："
                    f"{type(exc).__name__}: {exc}"
                ),
                meta={"source": f"mcp:{self.alias}", "remote_tool": tool},
                latency_ms=elapsed_ms(),
            )

        # MCP 的 content 是块数组（文本/图片/资源）。当前只需要文本；
        # 遍历而不是取 [0]，以后 server 返回多个块也不会静默丢内容。
        text = "\n".join(
            block.text
            for block in result.content
            if getattr(block, "text", None)
        )

        if result.isError:
            return ToolResult(
                ok=False,
                error=text or "MCP 工具返回 isError（没有附带错误文本）",
                meta={"source": f"mcp:{self.alias}", "remote_tool": tool},
                latency_ms=elapsed_ms(),
            )

        return ToolResult(
            ok=True,
            content=text,
            meta={"source": f"mcp:{self.alias}", "remote_tool": tool},
            latency_ms=elapsed_ms(),
        )

    async def aclose(self) -> None:
        """空实现：连接由 stdio_tool_source 的上下文管理器关闭。

        为什么这里不能自己关：session 和子进程是一对，「谁创建谁关闭」。
        如果这里也关一次，退出时会出现「对已关闭的 session 发关闭请求」，
        在 Windows 上表现为进程已退出、再 kill 一次报错。
        """
        return None


# --------------------------------------------------------------------------- #
# 连接
# --------------------------------------------------------------------------- #

@asynccontextmanager
async def stdio_tool_source(
    alias: str,
    *,
    command: str,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    init_timeout: float = 30.0,
    call_timeout: float = 30.0,
) -> AsyncIterator[StdioMCPToolSource]:
    """起一个 stdio MCP server 子进程，完成 initialize，返回工具源。

    `command` 省略时上层会传 `sys.executable` —— 用当前 venv 的解释器，
    避免「系统里有两个 python，子进程装不上依赖」这类问题。

    `env` 会与当前进程环境合并：MCP server 经常需要读自己的 .env / API key。
    代价是子进程能看到本进程的全部环境变量 —— 对本地可信 server 可接受，
    接第三方 server 时应改成显式白名单。
    """
    params = StdioServerParameters(
        command=command,
        args=list(args or []),
        # 合并而不是替换：SDK 默认只传一份过滤后的最小环境，
        # 连 PYTHONPATH 都可能缺，server 一 import 就挂。
        env={**os.environ, **(env or {})},
        cwd=str(cwd) if cwd else None,
        # JSON-RPC 帧统一 UTF-8：Windows 默认 gbk，中文工具结果会炸在协议层。
        encoding="utf-8",
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            # initialize 有超时：server 卡在加载模型（比如 BGE）时，
            # 不能让整个应用启动流程无限挂住。
            await asyncio.wait_for(session.initialize(), timeout=init_timeout)
            yield StdioMCPToolSource(alias, session, timeout=call_timeout)
