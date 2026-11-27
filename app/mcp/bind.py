"""app/mcp/bind.py — 把 MCP 工具源批量注册进 ToolRegistry。

## 为什么单独一层，不塞进 mcp_client

`mcp_client` 负责**协议**（SDK ↔ MCPToolSource）。
这里负责**装配**（source + registry + 命名 + 白名单 + 冲突处理）。

分开的好处：测试 bind 不需要起子进程、不需要 SDK ——
传一个假的 MCPToolSource 就能验「白名单过滤 / 名字规范化 / 冲突跳过」。

## 白名单不是可选项

工具 schema 会全部进 prompt。挂一个工具很多的 server（GitHub MCP 有几十个），
光工具定义就能吃掉几千 token，而 99% 的工具当前场景用不上。

所以配置支持按 alias 给 allowlist：

    MCP_SERVERS=[{"alias":"hr","args":[...],"allowlist":["hr.get_leave_balance"]}]

**匹配的是远端原名**（带点号的那个），不是本地暴露名。
理由：写配置的人看的是 server 的文档，文档里写的是原名。
"""

from __future__ import annotations

from functools import partial
from typing import Iterable

from harness.mcp import MCPToolSource, exposed_tool_name
from harness.tools import ToolRegistry, ToolSpec


async def bind_sources(
    registry: ToolRegistry,
    sources: Iterable[MCPToolSource],
    *,
    allowlists: dict[str, set[str]] | None = None,
    timeout: float = 30.0,
) -> list[ToolSpec]:
    """把每个 source 的工具注册进 registry，返回成功注册的 ToolSpec。

    单个 source 挂掉不影响其它 source：外部工具是**增强**，
    不是服务启动的必要条件。连不上就跳过并打一行 WARN，
    /health 仍然正常、本地工具仍然可用。
    """
    allowlists = allowlists or {}
    bound: list[ToolSpec] = []

    for source in sources:
        try:
            tools = await source.list_tools()
        except Exception as exc:  # noqa: BLE001 - 外部依赖，失败跳过
            print(
                f"[WARN] MCP server '{source.alias}' 列举工具失败，已跳过："
                f"{type(exc).__name__}: {exc}"
            )
            continue

        allow = allowlists.get(source.alias) or set()
        for tool in tools:
            if allow and tool.name not in allow:
                continue

            name = exposed_tool_name(source.alias, tool.name)
            if name in registry:
                # 两个 server 暴露同名工具，或者和本地工具撞了。
                # 静默覆盖会让「模型调的是谁」变得不可预期，所以跳过 + 告警。
                print(f"[WARN] MCP 工具名冲突，已跳过：{name}（来自 {source.alias}）")
                continue

            spec = registry.register_remote(
                name=name,
                # 前缀让模型（和看 trace 的人）一眼知道这是外部系统。
                description=f"[{source.alias}] {tool.description}".strip(),
                parameters=tool.parameters,
                # partial 把「远端原名」钉在闭包里 ——
                # 模型给的是 mcp__hr__get_leave_balance，发出去的是 hr.get_leave_balance。
                caller=partial(source.call, tool.name),
                timeout=timeout,
                source=f"mcp:{source.alias}",
            )
            bound.append(spec)

    return bound
