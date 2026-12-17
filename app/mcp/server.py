"""app/mcp/server.py — 把 ToolRegistry 以 MCP 协议暴露（stdio 传输）。

    python -m app.mcp.server

## 一套定义，两种暴露

这个项目本来就有一套工具定义：`app/tools/*.py` 用 `@registry.tool` 注册，
`harness/tools.py` 从函数签名 + docstring 反射生成 JSON Schema。同一份定义
已经被 ReAct 循环通过 OpenAI function calling 使用。

MCP Server 不重写任何工具，只做协议翻译：

    registry.specs()        → tools/list   （name / description / inputSchema）
    registry.call(name, args) → tools/call （参数校验、超时、异常已在内核收敛）

好处不是"少写代码"，而是**不会漂移**：改一次 docstring，两条链路同时生效。
如果这里复制一份工具实现，迟早出现"REST 能查到、MCP 查不到"的鬼故事。

## stdio 传输：stdout 是协议通道，不是日志

JSON-RPC 帧直接写在 `sys.stdout` 上。任何一行 `print("...")` 都会插到帧中间，
客户端解析失败 → 连接直接断，而且报错通常只说 "connection closed"，
排查成本极高。所以：

1. 本文件在**建运行时之前**把 `sys.stdout` 指向 stderr；
2. 但 `stdio_server()` 默认用 `sys.stdout.buffer`，重定向后它会写错地方，
   所以必须在重定向**之前**抓住真正的 stdout，显式传给 `stdio_server`；
3. 项目里原有的 `print("[WARN] ...")`（Qdrant 降级、embedding 加载等）
   因此全部安全地落到 stderr。

MCP 规范里 stdio server 的 stderr 是"自由日志通道"，客户端会转发到自己的日志。
"""

from __future__ import annotations

import asyncio
import logging
import sys
from io import TextIOWrapper
from pathlib import Path
from typing import Any

import anyio
import mcp.types as types
from mcp.server import InitializationOptions, NotificationOptions, Server
from mcp.server.stdio import stdio_server

# 支持以脚本方式直跑（python <项目根>/app/mcp/server.py）：把项目根补进 sys.path。
# 注意 `python -m app.mcp.server` 在 import 本文件**之前**就要能解析到 app 包，
# 所以那种启动方式仍要求 cwd=项目根，或在 host 配置里设 PYTHONPATH。
# （Claude Desktop 的配置里两者都支持；Cursor 用 env.PYTHONPATH 更稳。）
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.infra.db_stores import build_ticket_store  # noqa: E402
from app.infra.embedding import Embedder  # noqa: E402
from app.infra.qdrant import QdrantStore  # noqa: E402
from app.mcp.export import to_mcp_result, to_mcp_tool  # noqa: E402
from app.services.retrieval import build_retriever  # noqa: E402
from app.tools.knowledge import register_knowledge_tools  # noqa: E402
from app.tools.misc import register_misc_tools  # noqa: E402
from app.tools.ticket import register_ticket_tools  # noqa: E402
from harness.tools import ToolRegistry  # noqa: E402

SERVER_NAME = "kb-agent"
# 和 FastAPI 的 app.version 保持一致。
# 不传的话 SDK 会用 mcp 包自己的版本（实测会报 v1.30.0），
# host 的工具面板里就会显示成"kb-agent v1.30.0"，看着像另一个项目。
SERVER_VERSION = "0.1.0"


# --------------------------------------------------------------------------- #
# 运行时
# --------------------------------------------------------------------------- #

def build_registry() -> tuple[ToolRegistry, QdrantStore]:
    """组装与 `app.main.lifespan` 同一套工具。

    为什么连注册顺序都保持一致：工具列表就是模型的"可选动作集合"，
    两个入口给的顺序/描述不同，行为就会不同。这里唯一的区别是
    没有 AgentLoop —— MCP 的调用方是外部 host（Cursor / Claude Desktop），
    由**它的**模型决定调哪个工具，我们只负责执行。
    """
    settings = get_settings()

    embedder = Embedder.from_settings(settings)
    store = QdrantStore.from_settings(settings)
    # 和 Web 入口共用同一个组装函数，否则 MCP 的 search_knowledge
    # 会退回纯向量（2026-12-17 修复）。
    retriever, _ = build_retriever(settings, embedder, store)
    tickets = build_ticket_store(settings)

    registry = ToolRegistry()
    register_knowledge_tools(registry, retriever)
    register_ticket_tools(registry, tickets)
    register_misc_tools(registry)
    return registry, store


def build_server(registry: ToolRegistry) -> Server:
    """把注册表挂到 MCP 的 list_tools / call_tool 两个原语上。"""
    server = Server(SERVER_NAME)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        """tools/list：MCP 客户端启动时拉一次，用于展示和给模型看。"""
        return [to_mcp_tool(spec) for spec in registry.specs()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """tools/call：执行并保证**永远返回可读结果**。

        registry.call 已经把所有失败收敛成 ToolResult（未注册 / 参数错 /
        超时 / 异常），所以这里不需要 try/except —— 异常只会来自注册表
        自身（比如 python 层 bug），那种情况应该让协议层看到错误，
        而不是伪装成工具失败。
        """
        return to_mcp_result(await registry.call(name, arguments))

    return server


# --------------------------------------------------------------------------- #
# 传输
# --------------------------------------------------------------------------- #

def _log(message: str) -> None:
    """stderr 日志。flush 是必须的：stdio server 的日志经常被重定向到文件，
    不 flush 的话崩溃时最后几行会丢 —— 而最后几行通常才是原因。"""
    print(f"[MCP] {message}", file=sys.stderr, flush=True)


async def _serve() -> None:
    # ① 先抓住真正的 stdout（协议通道），再把 print 全部赶到 stderr。
    #    顺序不能反：stdio_server 默认读 sys.stdout.buffer。
    protocol_stdout = sys.stdout
    sys.stdout = sys.stderr

    try:
        _log("正在加载 embedding 模型与工具注册表……")
        registry, store = build_registry()
        _log(f"工具注册完成：{len(registry)} 个 —— {', '.join(registry.names())}")

        server = build_server(registry)

        # ② 显式传流：stdin 用当前的（仍是真 stdin），stdout 用重定向前抓住的那个。
        #    编码强制 utf-8：Windows 默认 gbk，中文工具结果会在协议层炸掉。
        stdin = anyio.wrap_file(
            TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        )
        stdout = anyio.wrap_file(
            TextIOWrapper(protocol_stdout.buffer, encoding="utf-8")
        )

        try:
            async with stdio_server(stdin=stdin, stdout=stdout) as (read, write):
                _log("stdio 传输就绪（stdout 只走 JSON-RPC，日志全部在本通道）")
                # 显式给 InitializationOptions：名字/版本是我们自己的，
                # capabilities 由 Server 根据已注册的 handler 推导
                # （只注册了 tools，所以不会凭空声称支持 resources/prompts）。
                await server.run(
                    read,
                    write,
                    InitializationOptions(
                        server_name=SERVER_NAME,
                        server_version=SERVER_VERSION,
                        capabilities=server.get_capabilities(
                            NotificationOptions(), {}
                        ),
                    ),
                )
        finally:
            await store.close()

    finally:
        # 恢复现场：被当模块 import 时（比如单测）不要让全局 stdout 永久错位。
        sys.stdout = protocol_stdout


def main() -> None:
    # logging 也要显式指到 stderr：默认 lastResort handler 走 stderr，
    # 但有些库会自己 basicConfig 到 stdout，所以这里先占位。
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="[MCP] %(levelname)s %(name)s: %(message)s",
    )
    # httpx / qdrant 每个请求都打一行 INFO，会把真正的警告淹掉。
    # MCP host 的日志面板通常很窄，保持干净比"什么都记"更有用。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("qdrant_client").setLevel(logging.WARNING)

    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        # 客户端关连接时 stdio_server 正常退出；Ctrl+C 只发生在手动调试。
        _log("收到中断，退出")


if __name__ == "__main__":
    main()
