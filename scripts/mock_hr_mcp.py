"""Mock HR MCP server（stdio）—— 演示「Agent 调外部业务系统」。

    python scripts/mock_hr_mcp.py

## 为什么自己写，而不是接社区 server

1. **确定性**：余额是固定数据，演示/截图/测试不依赖网络和第三方账号；
2. **不花钱**：不调外部 API；
3. **能讲业务故事**：知识库只能回答"制度说年假几天"，
   而"**我**还剩几天"必须查 HR 系统。这正是 MCP 存在的理由 ——
   个人实时数据不该被塞进向量库。

## 工具名故意带点号

`hr.get_leave_balance` 是社区最常见的 `server.tool` 命名。
但 OpenAI 兼容接口的 function name 只允许 `[A-Za-z0-9_-]`，
点号会让整个请求 400 —— 客户端必须把它规范化成
`mcp__hr__get_leave_balance`（见 harness/mcp.py）。

这个 server 就是那条规则的活证据：如果规范化没做对，
下面这个工具根本挂不进 Agent。

## stdout 是协议通道

这个脚本不打印任何东西到 stdout。调试信息一律走 stderr。
"""

from __future__ import annotations

import asyncio
import json
import sys

import mcp.types as types
from mcp.server import InitializationOptions, NotificationOptions, Server
from mcp.server.stdio import stdio_server

TOOL_NAME = "hr.get_leave_balance"

# 演示数据。金额/天数固定，保证每次演示结论一致。
_EMPLOYEES: dict[str, dict[str, object]] = {
    "E1001": {
        "name": "张伟",
        "department": "产品部",
        "total_days": 10,
        "used_days": 3,
        "remaining_days": 7,
        "expire_note": "其中 2 天需在 2026-12-31 前使用",
    },
    "E1002": {
        "name": "李娜",
        "department": "研发部",
        "total_days": 10,
        "used_days": 10,
        "remaining_days": 0,
        "expire_note": "",
    },
}


def _log(message: str) -> None:
    print(f"[mock-hr] {message}", file=sys.stderr, flush=True)


def build_server() -> Server:
    server = Server("mock-hr")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=TOOL_NAME,
                description=(
                    "查询某个员工的**个人**年假余额：总额、已用、剩余。"
                    "这是个人实时数据，员工手册里没有；"
                    "用户问『我的年假还有几天 / 还剩多少』时必须调用。"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "employee_id": {
                            "type": "string",
                            "description": (
                                "员工工号，形如 E1001。"
                                "演示环境默认 E1001（当前登录用户）；"
                                "用户没报工号时不要编，直接用默认值。"
                            ),
                        }
                    },
                    "required": [],
                },
            )
        ]

    @server.call_tool()
    async def call_tool(
        name: str, arguments: dict[str, object]
    ) -> types.CallToolResult:
        if name != TOOL_NAME:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"未知工具: {name}")],
                isError=True,
            )

        employee_id = str(arguments.get("employee_id") or "E1001")
        record = _EMPLOYEES.get(employee_id)
        if record is None:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=(
                            f"未找到员工 {employee_id}。"
                            f"演示数据只有：{', '.join(sorted(_EMPLOYEES))}"
                        ),
                    )
                ],
                isError=True,
            )

        _log(f"查询 {employee_id} → 剩余 {record['remaining_days']} 天")
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "employee_id": employee_id,
                            "name": record["name"],
                            "department": record["department"],
                            "year": 2026,
                            "total_days": record["total_days"],
                            "used_days": record["used_days"],
                            "remaining_days": record["remaining_days"],
                            "expire_note": record["expire_note"],
                            "as_of": "2026-11-19",
                        },
                        ensure_ascii=False,
                    ),
                )
            ]
        )

    return server


async def main() -> None:
    server = build_server()
    async with stdio_server() as (read, write):
        _log("stdio 就绪（工具 %s）" % TOOL_NAME)
        await server.run(
            read,
            write,
            InitializationOptions(
                server_name="mock-hr",
                server_version="0.1.0",
                capabilities=server.get_capabilities(NotificationOptions(), {}),
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
