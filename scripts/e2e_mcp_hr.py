"""端到端：问「我的年假还有几天」→ 真实 MCP 子进程 → trace 落盘。

    python scripts/e2e_mcp_hr.py                 # 确定性跑法（FakeLLM，推荐）
    python scripts/e2e_mcp_hr.py --llm real      # 真模型（需要 API key + Qdrant）

## 为什么默认用 FakeLLM

这条链路要证明的是**工程连接**，不是模型智商：

    registry 里有 mcp__hr__get_leave_balance（合法函数名）
      → 内核把 tool_call 分发到远程 source
      → 真实子进程（scripts/mock_hr_mcp.py）走 stdio JSON-RPC
      → 返回 ToolResult
      → loop 写进 messages 与 trace

模型选择哪个工具是概率事件，放进验收脚本会让「链路通不通」变成抽奖。
FakeLLM 只做一件事：按预设发一个合法的 tool_call，然后基于 observation 回答。
`--llm real` 才验证「模型会不会主动选这个工具」。

## 这个脚本同时验证三件事

    ① 命名规范化：远端 `hr.get_leave_balance` → 暴露 `mcp__hr__get_leave_balance`
    ② 远端正名：发给 server 的仍然是带点号的原名（映射没丢）
    ③ trace provenance：step 里带 tool_source=mcp:hr，能追到哪个 server
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import get_settings  # noqa: E402
from app.infra.db_stores import build_ticket_store  # noqa: E402
from app.infra.embedding import Embedder  # noqa: E402
from app.infra.llm import OpenAILLMClient  # noqa: E402
from app.infra.mcp_client import stdio_tool_source  # noqa: E402
from app.infra.qdrant import QdrantStore  # noqa: E402
from app.mcp.bind import bind_sources  # noqa: E402
from app.services.retrieval import Retriever  # noqa: E402
from app.tools.knowledge import register_knowledge_tools  # noqa: E402
from app.tools.misc import register_misc_tools  # noqa: E402
from app.tools.ticket import register_ticket_tools  # noqa: E402
from harness.loop import (  # noqa: E402
    DEFAULT_SYSTEM_PROMPT,
    AgentLoop,
    LLMDelta,
    LLMResponse,
    ToolCall,
)
from harness.tools import ToolRegistry  # noqa: E402
from harness.trace import replay  # noqa: E402

QUESTION = "我的年假还有几天？"
REMOTE_TOOL = "hr.get_leave_balance"
EXPOSED_TOOL = "mcp__hr__get_leave_balance"

# 真模型跑法需要一个更明确的提示：默认 prompt 只教了它 search_knowledge，
# 不知道 [hr] 前缀代表个人实时数据。这条只在本脚本里加，不动应用默认值。
REAL_PROMPT = DEFAULT_SYSTEM_PROMPT + (
    "\n\n补充：工具描述里带 [hr] 前缀的是外部业务系统，"
    "查询的是个人实时数据（如年假余额）。这类问题知识库里没有，"
    "必须调用该工具，不要凭手册条款推算个人额度。"
)


# --------------------------------------------------------------------------- #
# 假 LLM：两轮脚本
# --------------------------------------------------------------------------- #

class ScriptedLLM:
    """第一轮发 tool_call，第二轮读 observation 回答。

    刻意不做任何"理解"：它只是把「模型本会做的事」固定下来，
    让验收可重复。真正的模型判断由 `--llm real` 覆盖。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages, tools=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})

        if not any(m.get("role") == "tool" for m in messages):
            args = {"employee_id": "E1001"}
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="call_hr_1",
                        name=EXPOSED_TOOL,
                        arguments=args,
                        raw_arguments=json.dumps(args, ensure_ascii=False),
                    )
                ],
                finish_reason="tool_calls",
                prompt_tokens=120,
                completion_tokens=18,
            )

        observation = messages[-1].get("content") or "{}"
        try:
            data = json.loads(observation)
        except json.JSONDecodeError:
            data = {}

        remaining = data.get("remaining_days", "未知")
        note = data.get("expire_note") or ""
        answer = (
            f"你（{data.get('name', '当前用户')}）2026 年度年假共 "
            f"{data.get('total_days', '?')} 天，已用 {data.get('used_days', '?')} 天，"
            f"**还剩 {remaining} 天**。"
        )
        if note:
            answer += f"\n\n提示：{note}。"
        return LLMResponse(
            content=answer,
            finish_reason="stop",
            prompt_tokens=260,
            completion_tokens=48,
        )

    async def chat_stream(self, messages, tools=None):
        resp = await self.chat(messages, tools)
        if resp.content:
            yield LLMDelta(content=resp.content)
        yield LLMDelta(
            tool_calls=resp.tool_calls,
            finish_reason=resp.finish_reason,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
        )


# --------------------------------------------------------------------------- #
# 组装
# --------------------------------------------------------------------------- #

def build_registry(settings) -> ToolRegistry:
    """和 app.main.lifespan 同一套本地工具 + 同一套注册顺序。"""
    embedder = Embedder.from_settings(settings)
    store = QdrantStore.from_settings(settings)
    retriever = Retriever.from_infra(embedder, store)
    tickets = build_ticket_store(settings)

    registry = ToolRegistry()
    register_knowledge_tools(registry, retriever)
    register_ticket_tools(registry, tickets)
    register_misc_tools(registry)
    return registry


def _print_trace(settings, trace_id: str) -> list[dict[str, Any]]:
    records = replay(settings.trace_dir, trace_id, artifact_dir=settings.artifact_dir)
    day = datetime.now().strftime("%Y-%m-%d")
    print(f"\n  trace 文件：{Path(settings.trace_dir) / (day + '.jsonl')}")
    print(f"  trace_id  ：{trace_id}")
    for record in records:
        if record.get("kind") == "step":
            extra = ""
            if record.get("tool_source"):
                extra += f"  tool_source={record['tool_source']}"
            if record.get("citations_total"):
                extra += f"  citations={record['citations_total']}"
            print(
                f"  step {record.get('step')}: tool={record.get('tool') or '-'} "
                f"ok={record.get('ok')} {record.get('latency_ms')}ms{extra}"
            )
            if record.get("tool"):
                print(f"          args       = "
                      f"{json.dumps(record.get('args'), ensure_ascii=False)}")
                print(f"          obs_preview= {record.get('obs_preview', '')[:120]}")
                if record.get("observation"):
                    print(f"          obs_full   = {record['observation'][:200]}")
        else:
            print(
                f"  final : stop_reason={record.get('stop_reason')} "
                f"tokens={record.get('tokens')} "
                f"answer={record.get('answer_preview', '')[:80]}"
            )
    return records


async def run(llm_kind: str) -> int:
    settings = get_settings()
    registry = build_registry(settings)

    async with AsyncExitStack() as stack:
        # 真实子进程：python scripts/mock_hr_mcp.py
        source = await stack.enter_async_context(
            stdio_tool_source(
                "hr",
                command=sys.executable,
                args=[str(ROOT / "scripts" / "mock_hr_mcp.py")],
                cwd=ROOT,
                init_timeout=20.0,
                call_timeout=20.0,
            )
        )

        bound = await bind_sources(
            registry,
            [source],
            # 白名单匹配远端原名（带点号）
            allowlists={"hr": {REMOTE_TOOL}},
            timeout=20.0,
        )

        print("=" * 68)
        print("① 工具注册（命名规范化）")
        print("=" * 68)
        print(f"  远端原名    : {REMOTE_TOOL}")
        print(f"  本地暴露名  : {bound[0].name if bound else '（未注册）'}")
        print(f"  tool_source : {bound[0].source if bound else '-'}")
        print(f"  registry    : {len(registry)} 个工具，"
              f"包含暴露名={EXPOSED_TOOL in registry}，"
              f"包含点号名={REMOTE_TOOL in registry}")
        if not bound or bound[0].name != EXPOSED_TOOL:
            print("  FAIL: 工具没有按预期注册")
            return 1

        llm = OpenAILLMClient.from_settings(settings) if llm_kind == "real" else ScriptedLLM()
        loop = AgentLoop(
            llm=llm,
            registry=registry,
            system_prompt=REAL_PROMPT if llm_kind == "real" else DEFAULT_SYSTEM_PROMPT,
            trace_dir=settings.trace_dir,
            artifact_dir=settings.artifact_dir,
            max_steps=6,
            token_budget=settings.token_budget,
        )

        print()
        print("=" * 68)
        print(f"② 提问：{QUESTION}（LLM={llm_kind}）")
        print("=" * 68)
        result = await loop.run(QUESTION)

        print(f"  stop_reason : {result.stop_reason.value}")
        print(f"  steps       : {result.steps}")
        print(f"  answer      :\n    {result.answer}")

        if llm_kind == "real":
            await llm.aclose()

    print()
    print("=" * 68)
    print("③ trace 证据")
    print("=" * 68)
    records = _print_trace(settings, result.trace_id)

    # ---------------- 断言 ----------------
    mcp_steps = [
        r for r in records
        if r.get("kind") == "step" and r.get("tool") == EXPOSED_TOOL
    ]
    ok = (
        bool(mcp_steps)
        and mcp_steps[0].get("ok") is True
        and mcp_steps[0].get("tool_source") == "mcp:hr"
        and "7" in result.answer
    )
    print()
    print("=" * 68)
    print(f"E2E MCP: {'PASS' if ok else 'FAIL'}")
    print("=" * 68)
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--llm",
        choices=("fake", "real"),
        default="fake",
        help="fake=确定性脚本（默认）；real=真模型（需 API key 与 Qdrant）",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.llm)))


if __name__ == "__main__":
    main()
