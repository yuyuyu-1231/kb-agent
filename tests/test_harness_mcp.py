"""tests/test_harness_mcp.py — MCP 接入的内核行为（不起子进程、不依赖 SDK）。

覆盖四类问题：

    ① 命名规范化：点号/斜杠/超长 → 合法函数名，且映射可逆
    ② 远程注册：跳过 pydantic 校验、ToolResult 透传、非法名字启动即失败
    ③ 装配：白名单过滤、撞名跳过、单个 source 失败不影响其它
    ④ 内核解耦：loop 用 result_kind 判断工单，不再认工具名
"""

from __future__ import annotations

import json
import re

import pytest

from harness.loop import AgentLoop, LLMDelta, LLMResponse, ToolCall
from harness.mcp import RemoteToolDef, exposed_tool_name
from harness.tools import ToolRegistry, ToolResult
from app.mcp.bind import bind_sources

# OpenAI function name 的真实约束。所有暴露名都必须过这个正则。
_OPENAI_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


# --------------------------------------------------------------------------- #
# ① 命名
# --------------------------------------------------------------------------- #

def test_exposed_name_strips_duplicate_alias_prefix() -> None:
    """`hr.get_leave_balance` + alias=hr → 不要把 hr 写两遍。"""
    assert exposed_tool_name("hr", "hr.get_leave_balance") == (
        "mcp__hr__get_leave_balance"
    )


def test_exposed_name_replaces_illegal_chars() -> None:
    assert exposed_tool_name("hr", "leave/balance") == "mcp__hr__leave_balance"
    assert exposed_tool_name("my.server", "a.b c") == "mcp__my_server__a_b_c"


def test_exposed_name_never_exceeds_openai_limit() -> None:
    long_name = "very_long_tool_name_" * 8  # 160 字符
    name = exposed_tool_name("hr", long_name)

    assert len(name) == 64
    assert _OPENAI_NAME.fullmatch(name)


def test_exposed_name_is_unique_after_truncation() -> None:
    """截断不能只用 [:64]：前 64 位相同的两个名字必须仍然不同。"""
    base = "x" * 80
    a = exposed_tool_name("hr", base + "_a")
    b = exposed_tool_name("hr", base + "_b")

    assert a != b
    assert len(a) == len(b) == 64


async def test_exposed_name_reversible_through_registry() -> None:
    """模型看到的是暴露名，发给 server 的必须是远端原名。"""
    source = _FakeSource(
        alias="hr",
        tools=[RemoteToolDef(
            name="hr.get_leave_balance",
            description="查余额",
            parameters={"type": "object", "properties": {}},
        )],
        result=ToolResult(ok=True, content='{"remaining_days": 7}'),
    )
    registry = ToolRegistry()

    bound = await bind_sources(registry, [source])

    assert [s.name for s in bound] == ["mcp__hr__get_leave_balance"]
    result = await registry.call("mcp__hr__get_leave_balance", {"employee_id": "E1001"})

    assert result.ok is True
    assert result.content == '{"remaining_days": 7}'
    assert source.calls == [("hr.get_leave_balance", {"employee_id": "E1001"})]


# --------------------------------------------------------------------------- #
# ② 远程注册
# --------------------------------------------------------------------------- #

def test_register_remote_rejects_illegal_name() -> None:
    """宁可启动时炸，也不要在请求时被网关 400。"""
    registry = ToolRegistry()

    with pytest.raises(ValueError, match="非法工具名"):
        registry.register_remote(
            name="hr.get_leave_balance",  # 点号
            description="x",
            parameters={},
            caller=_never_called,
        )


def test_register_remote_rejects_duplicate() -> None:
    registry = ToolRegistry()
    registry.register_remote(
        name="mcp__hr__x", description="a", parameters={}, caller=_never_called
    )

    with pytest.raises(ValueError, match="重复注册"):
        registry.register_remote(
            name="mcp__hr__x", description="b", parameters={}, caller=_never_called
        )


async def test_remote_call_passes_args_through_without_pydantic() -> None:
    """远程工具没有本地 validator：参数不该被本地模型改写或丢弃。"""
    seen: list[dict] = []

    async def caller(args: dict) -> ToolResult:
        seen.append(args)
        return ToolResult(ok=True, content="ok")

    registry = ToolRegistry()
    registry.register_remote(
        name="mcp__hr__echo",
        description="echo",
        parameters={"type": "object", "properties": {"anything": {"type": "string"}}},
        caller=caller,
    )

    # 多传一个 schema 里没有的字段：本地不拦（远端才有权决定）
    result = await registry.call("mcp__hr__echo", {"anything": "1", "extra": 2})

    assert result.ok is True
    assert seen == [{"anything": "1", "extra": 2}]


async def test_remote_failure_is_passthrough_not_double_wrapped() -> None:
    """远端返回的 ToolResult 必须原样透传。

    回归点：如果 call() 再包一层 _to_content，
    模型会看到 {"ok": false, "error": ...} 的 JSON，而不是可读错误。
    """
    async def caller(args: dict) -> ToolResult:
        return ToolResult(ok=False, error="HR 系统 503")

    registry = ToolRegistry()
    registry.register_remote(
        name="mcp__hr__down", description="x", parameters={}, caller=caller
    )

    result = await registry.call("mcp__hr__down", {})

    assert result.ok is False
    assert result.error == "HR 系统 503"
    assert json.loads(result.to_message_content())["error"] == "HR 系统 503"


async def test_remote_args_must_be_object() -> None:
    registry = ToolRegistry()
    registry.register_remote(
        name="mcp__hr__echo", description="x", parameters={}, caller=_never_called
    )

    result = await registry.call("mcp__hr__echo", ["not", "a", "dict"])

    assert result.ok is False
    assert "JSON 对象" in (result.error or "")


# --------------------------------------------------------------------------- #
# ③ 装配
# --------------------------------------------------------------------------- #

async def test_bind_filters_by_allowlist() -> None:
    source = _FakeSource(
        alias="hr",
        tools=[
            RemoteToolDef(name="hr.get_leave_balance", parameters={}),
            RemoteToolDef(name="hr.list_employees", parameters={}),
        ],
        result=ToolResult(ok=True, content="ok"),
    )
    registry = ToolRegistry()

    bound = await bind_sources(
        registry, [source], allowlists={"hr": {"hr.get_leave_balance"}}
    )

    assert [s.name for s in bound] == ["mcp__hr__get_leave_balance"]
    assert "mcp__hr__list_employees" not in registry


async def test_bind_skips_collision_with_local_tool() -> None:
    registry = ToolRegistry()

    @registry.tool
    async def mcp__hr__dup() -> str:
        """本地工具，故意和远端撞名。"""
        return "local"

    source = _FakeSource(
        alias="hr",
        tools=[RemoteToolDef(name="hr.dup", parameters={})],
        result=ToolResult(ok=True, content="remote"),
    )

    bound = await bind_sources(registry, [source])

    assert bound == []
    assert (await registry.call("mcp__hr__dup", {})).content == "local"


async def test_bind_survives_one_broken_source() -> None:
    broken = _BrokenSource(alias="bad")
    good = _FakeSource(
        alias="hr",
        tools=[RemoteToolDef(name="hr.ping", parameters={})],
        result=ToolResult(ok=True, content="pong"),
    )
    registry = ToolRegistry()

    bound = await bind_sources(registry, [broken, good])

    assert [s.name for s in bound] == ["mcp__hr__ping"]


# --------------------------------------------------------------------------- #
# ④ 内核解耦：result_kind
# --------------------------------------------------------------------------- #

class ScriptedLLM:
    def __init__(self, *responses: LLMResponse) -> None:
        self._queue = list(responses)

    async def chat(self, messages, tools=None):
        return self._queue.pop(0)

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


def _tool_call(name: str, args: dict) -> LLMResponse:
    return LLMResponse(
        tool_calls=[ToolCall(id="c1", name=name, arguments=args,
                             raw_arguments=json.dumps(args, ensure_ascii=False))],
        finish_reason="tool_calls",
        prompt_tokens=10,
        completion_tokens=10,
    )


def _text(content: str) -> LLMResponse:
    return LLMResponse(content=content, finish_reason="stop",
                       prompt_tokens=10, completion_tokens=10)


async def test_loop_extracts_ticket_by_result_kind_not_name() -> None:
    """工具叫 submit_issue，但声明了 result_kind="ticket" → 仍然提取单号。"""
    registry = ToolRegistry()

    @registry.tool(result_kind="ticket")
    async def submit_issue(title: str) -> dict:
        """提交问题。

        Args:
            title: 标题
        """
        return {"ticket_id": "T-20261119-0001"}

    loop = AgentLoop(
        llm=ScriptedLLM(_tool_call("submit_issue", {"title": "x"}), _text("已建单")),
        registry=registry,
    )

    result = await loop.run("q")

    assert result.ticket_id == "T-20261119-0001"


async def test_loop_does_not_special_case_create_ticket_name() -> None:
    """名字叫 create_ticket 但没声明 result_kind → 不再被特殊对待。

    这条是防止硬编码回归：以前 loop 认名字，改名的工具就悄悄丢工单号。
    """
    registry = ToolRegistry()

    @registry.tool
    async def create_ticket(title: str) -> dict:
        """提交问题。

        Args:
            title: 标题
        """
        return {"ticket_id": "T-20261119-0001"}

    loop = AgentLoop(
        llm=ScriptedLLM(_tool_call("create_ticket", {"title": "x"}), _text("已建单")),
        registry=registry,
    )

    result = await loop.run("q")

    assert result.ticket_id is None


# --------------------------------------------------------------------------- #
# 替身
# --------------------------------------------------------------------------- #

async def _never_called(args: dict) -> ToolResult:  # pragma: no cover
    raise AssertionError("这个 caller 不应该被调用")


class _FakeSource:
    alias: str

    def __init__(self, *, alias: str, tools: list[RemoteToolDef],
                 result: ToolResult) -> None:
        self.alias = alias
        self._tools = tools
        self._result = result
        self.calls: list[tuple[str, dict]] = []

    async def list_tools(self) -> list[RemoteToolDef]:
        return self._tools

    async def call(self, tool: str, arguments: dict) -> ToolResult:
        self.calls.append((tool, arguments))
        return self._result

    async def aclose(self) -> None:
        return None


class _BrokenSource:
    def __init__(self, *, alias: str) -> None:
        self.alias = alias

    async def list_tools(self) -> list[RemoteToolDef]:
        raise ConnectionError("server 挂了")

    async def call(self, tool: str, arguments: dict) -> ToolResult:  # pragma: no cover
        raise AssertionError("不该被调用")

    async def aclose(self) -> None:  # pragma: no cover
        return None
