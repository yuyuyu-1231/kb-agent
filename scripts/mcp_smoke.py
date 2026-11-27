"""MCP Server 冒烟验证：不装 Claude Desktop / Cursor 也能跑通。

    python scripts/mcp_smoke.py

## 测什么

    ① initialize      协议握手，能力协商
    ② tools/list      工具清单（名字 / 描述 / 参数个数）
    ③ tools/call      search_knowledge 真检索（需要 Qdrant 有数据）
    ④ tools/call      current_time（不依赖向量库的工具也能跑）
    ⑤ tools/call      不存在的工具 → isError=True（错误语义，不是断连）

## 为什么用 stdio_client 起子进程，而不是直接 import build_server

直接 import 只能证明函数不报错，证明不了**协议层**是通的：
stdio 的读写、JSON-RPC 帧、UTF-8 编码、stdout 是否被日志污染 ——
这些恰恰是 MCP server 最容易翻车的地方（一行业务 print 就能毁掉整条连接）。

所以这里和真实 host（Cursor / Claude Desktop）走完全同一条路径：
spawn 子进程 → 管道通信 → 客户端解析。

## 前置条件

- `pip install -r requirements-mcp.txt`
- Qdrant 已启动且 `kb_chunks` 有数据（否则 ③ 会返回 isError，脚本判 FAIL）
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from io import TextIOWrapper
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

EXPECTED = {
    "search_knowledge",
    "read_document_page",
    "list_documents",
    "create_ticket",
    "check_ticket_status",
    "current_time",
}


def _text(result: Any) -> str:
    """把 CallToolResult.content 里的文本块拼起来。

    只取 text 块：现在没有图片/资源块，但按协议遍历一遍，
    以后加了 resources 也不会静默漏掉。
    """
    parts: list[str] = []
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)


async def run() -> int:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp.server"],
        cwd=str(ROOT),
        env={
            **os.environ,
            # 子进程的 stderr 编码必须和**终端对 stderr** 的解码一致，
            # 否则服务端日志会变成乱码（UTF-8 字节被 GBK 解码）。
            #
            # 这里跟 sys.stderr 而不是 sys.stdout：Windows 上两者可能不同
            # （实测 stdout=utf-8、stderr=gbk）。
            #
            # 注意：这**不影响协议**。app/mcp/server.py 里显式用 UTF-8 包了
            # JSON-RPC 的流，不会走 PYTHONIOENCODING。
            "PYTHONIOENCODING": sys.stderr.encoding or "utf-8",
        },
        encoding="utf-8",
    )

    # 服务端 stderr 直接透到我们的 stderr：连不上 Qdrant、模型加载慢
    # 这类问题只有看它的日志才知道。
    errlog = TextIOWrapper(
        sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True
    )

    failures: list[str] = []
    checks = 0

    async with stdio_client(params, errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            # ---------------- ① initialize ----------------
            init = await session.initialize()
            print("=" * 68)
            print("① initialize")
            print("=" * 68)
            print(f"  server        : {init.serverInfo.name} "
                  f"v{init.serverInfo.version or 'unknown'}")
            print(f"  protocol      : {init.protocolVersion}")
            # 只列**非空**能力：model_dump() 会把未启用的字段也列出来（值为 None），
            # 全打出来会让人误以为我们提供了 prompts / resources。
            caps = [
                name
                for name, value in init.capabilities.model_dump().items()
                if value is not None
            ]
            print(f"  capabilities  : {caps}")
            checks += 1

            # ---------------- ② tools/list ----------------
            print()
            print("=" * 68)
            print("② tools/list")
            print("=" * 68)
            listed = (await session.list_tools()).tools
            names = {t.name for t in listed}
            print(f"  共 {len(listed)} 个工具：")
            for tool in listed:
                props = (tool.inputSchema or {}).get("properties", {})
                print(f"    - {tool.name:<20} 参数 {len(props)} 个   "
                      f"{(tool.description or '').splitlines()[0][:42]}")
            missing = EXPECTED - names
            extra = names - EXPECTED
            print(f"  期望 {len(EXPECTED)} 个，缺失={sorted(missing) or '无'}，"
                  f"多出={sorted(extra) or '无'}")
            checks += 1
            if missing:
                failures.append(f"tools/list 缺失工具: {sorted(missing)}")

            # ---------------- ③ search_knowledge ----------------
            print()
            print("=" * 68)
            print("③ tools/call search_knowledge")
            print("=" * 68)
            result = await session.call_tool(
                "search_knowledge",
                {"query": "年假 有多少天", "top_k": 3},
                read_timeout_seconds=None,
            )
            body = _text(result)
            print(f"  isError = {result.isError}")
            if result.isError:
                print(f"  返回    = {body[:300]}")
                failures.append("search_knowledge 返回 isError（Qdrant 未启动或未入库？）")
            else:
                try:
                    hits = json.loads(body)
                except json.JSONDecodeError:
                    hits = []
                    failures.append("search_knowledge 返回的不是 JSON 数组")
                print(f"  命中 {len(hits)} 条：")
                for hit in hits[:3]:
                    text = str(hit.get("text", "")).replace("\n", " ")
                    print(f"    - {hit.get('doc_name','?')} "
                          f"p{hit.get('page_no','?')}  "
                          f"score={hit.get('score')}  {text[:36]}…")
                if not hits:
                    failures.append("search_knowledge 命中 0 条（collection 是空的？）")
                if hits and not all(
                    {"doc_name", "page_no", "text"} <= set(h.keys()) for h in hits
                ):
                    failures.append("search_knowledge 返回字段不完整")
            checks += 1

            # ---------------- ④ current_time ----------------
            print()
            print("=" * 68)
            print("④ tools/call current_time（不依赖向量库）")
            print("=" * 68)
            now = await session.call_tool("current_time", {})
            now_text = _text(now)
            print(f"  isError = {now.isError}")
            print(f"  返回    = {now_text[:160]}")
            checks += 1
            if now.isError:
                failures.append("current_time 返回 isError")

            # ---------------- ⑤ 错误语义 ----------------
            print()
            print("=" * 68)
            print("⑤ tools/call 不存在的工具 → 期望 isError=True 且连接不断")
            print("=" * 68)
            bad = await session.call_tool("no_such_tool", {})
            bad_text = _text(bad)
            print(f"  isError = {bad.isError}")
            print(f"  返回    = {bad_text[:200]}")
            checks += 1
            if not bad.isError:
                failures.append("未知工具没有返回 isError")

            # ⑤ 之后再拉一次工具列表：证明错误之后连接仍然可用
            # （如果协议流被 stdout 日志污染，这里会直接抛异常/超时）
            again = (await session.list_tools()).tools
            print(f"  错误之后再取工具列表：{len(again)} 个（连接仍可用）")
            checks += 1
            if len(again) != len(listed):
                failures.append("错误调用后工具列表不一致，连接可能已损坏")

    print()
    print("=" * 68)
    if failures:
        print(f"MCP SMOKE: FAIL（{len(failures)} 项）")
        for item in failures:
            print(f"  - {item}")
    else:
        print(f"MCP SMOKE: PASS（{checks} 项检查全部通过）")
    print("=" * 68)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
