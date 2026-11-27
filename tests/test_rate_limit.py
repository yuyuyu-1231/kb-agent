"""tests/test_rate_limit.py — 限流两种后端的行为约定。

## 这套测试要守住什么

1. 进程内实现的行为不变：前 limit 次放行、第 limit+1 次拒绝、窗口过去后恢复。
2. 工厂在配置不完整时**回退而不是崩**（redis 没配 url、后端名字写错）。
3. Redis 不可用时**降级到进程内**，而不是放行 —— 这是安全边界。
4. 多个 RedisRateLimiter 实例共享同一份计数（模拟多 worker）。

## 为什么 Redis 用例默认跳过

和其它测试一样：pytest 不能依赖一个必须起容器的服务。
需要真验证时显式给地址：

    $env:REDIS_URL="redis://127.0.0.1:6379/0"
    python -m pytest tests/test_rate_limit.py -q

跳过的用例不算通过 —— 面试要说“跨进程生效”时，
证据来自 `scripts/verify_rate_limit.py --backend redis` 的两次真进程实测，
不是来自这里的单元测试。
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from app.api.auth import AccessControl
from app.infra.rate_limit import (
    ProcessRateLimiter,
    RedisRateLimiter,
    build_rate_limiter,
)
from app.infra.redis_client import RedisClient

REDIS_URL = os.getenv("REDIS_URL", "")

requires_redis = pytest.mark.skipif(
    not REDIS_URL,
    reason="需要真 Redis：设置 REDIS_URL=redis://127.0.0.1:6379/0",
)


# --------------------------------------------------------------------------- #
# 进程内实现
# --------------------------------------------------------------------------- #

async def test_process_allows_exactly_limit_times() -> None:
    limiter = ProcessRateLimiter(3, 60.0)

    results = [await limiter.allow("10.0.0.1") for _ in range(4)]

    assert results == [True, True, True, False]


async def test_process_counts_keys_independently() -> None:
    limiter = ProcessRateLimiter(1, 60.0)

    assert await limiter.allow("10.0.0.1") is True
    assert await limiter.allow("10.0.0.1") is False
    # 另一个 IP 不受影响 —— 这是 per-IP 限流的定义
    assert await limiter.allow("10.0.0.2") is True


async def test_process_window_rolls_over() -> None:
    """窗口过去之后恢复放行。

    用 50ms 窗口而不是 monkeypatch 时钟：monotonic 是 C 函数，
    patch 起来要改模块属性，反而比真睡一下更脆弱。
    """
    limiter = ProcessRateLimiter(1, 0.05)

    assert await limiter.allow("k") is True
    assert await limiter.allow("k") is False

    await asyncio.sleep(0.06)

    assert await limiter.allow("k") is True


def test_factory_falls_back_when_redis_url_missing(capsys) -> None:
    """配了 redis 但没给地址 → 进程内 + 一行 WARN。

    这条比“抛异常”重要：部署时漏配一个变量，
    服务应该降级可用，而不是起不来。
    """
    limiter = build_rate_limiter(limit=10, backend="redis", redis_url="")

    assert limiter.backend == "process"
    assert "REDIS_URL 为空" in capsys.readouterr().out


def test_factory_falls_back_on_unknown_backend(capsys) -> None:
    limiter = build_rate_limiter(limit=10, backend="memcached")

    assert limiter.backend == "process"
    assert "未知的 RATE_LIMIT_BACKEND" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 中间件装配
# --------------------------------------------------------------------------- #

async def _call_middleware(mw, ip: str) -> list[int]:
    """直接调 ASGI 中间件，才能伪造不同 IP。"""
    codes: list[int] = []

    for _ in range(3):
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/x",
            "headers": [(b"x-access-token", b"t")],
            "client": (ip, 1234),
        }
        out = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            out.append(msg)

        await mw(scope, receive, send)
        codes.append(
            next(m["status"] for m in out if m["type"] == "http.response.start")
        )
    return codes


async def test_middleware_awaits_injected_limiter() -> None:
    """注入的限流器必须被 await 到。

    回归点：`allow` 从同步改成 async 时，如果中间件漏了 await，
    协程对象永远为真，限流会静默失效 —— 而且所有 200，测试很容易忽略。
    """
    async def echo(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = ProcessRateLimiter(2, 60.0)
    mw = AccessControl(echo, token="t", rate_limit_per_minute=2, limiter=limiter)

    assert await _call_middleware(mw, "1.1.1.1") == [200, 200, 429]


# --------------------------------------------------------------------------- #
# 降级
# --------------------------------------------------------------------------- #

async def test_redis_failure_degrades_to_process_limiter() -> None:
    """Redis 连不上 → 本地计数仍然生效。

    这是安全边界：限流保护的是按量计费的 LLM 接口。
    失败时放行（fail-open）等于把账单交出去，所以这里必须是
    fail-closed 到"更弱的限流"，而不是"不限流"。

    用 6399 端口：本机和容器都不会占用，连接会立刻被拒绝。
    """
    limiter = RedisRateLimiter(
        RedisClient("redis://127.0.0.1:6399/0", timeout=0.1),
        limit=2,
        window=60.0,
    )

    assert await limiter.allow("a") is True
    assert await limiter.allow("a") is True
    assert await limiter.allow("a") is False
    assert limiter.fallbacks >= 3
    assert limiter.stats()["backend"] == "redis"

    await limiter.aclose()


# --------------------------------------------------------------------------- #
# 真 Redis（默认跳过）
# --------------------------------------------------------------------------- #

@pytest.fixture
async def redis_prefix():
    """每次用例一个独立前缀，结束后清理，避免影响别的用例。"""
    prefix = f"kb_test_{uuid.uuid4().hex[:8]}"
    try:
        yield prefix
    finally:
        client = RedisClient(REDIS_URL, prefix=prefix)
        try:
            async for key in client.client.scan_iter(match=f"{prefix}*"):
                await client.client.delete(key)
        finally:
            await client.close()


@requires_redis
async def test_redis_startup_ping(redis_prefix) -> None:
    limiter = RedisRateLimiter(
        RedisClient(REDIS_URL, prefix=redis_prefix), limit=5, window=60.0
    )

    assert await limiter.startup() is True

    await limiter.aclose()


@requires_redis
async def test_redis_two_instances_share_counter(redis_prefix) -> None:
    """两个实例（模拟两个 worker）必须看到同一份计数。

    这才是“跨进程”的最小证据：A 打满之后，B 立刻被拒，
    而不是各自从 0 开始。
    """
    a = RedisRateLimiter(
        RedisClient(REDIS_URL, prefix=redis_prefix), limit=3, window=60.0
    )
    b = RedisRateLimiter(
        RedisClient(REDIS_URL, prefix=redis_prefix), limit=3, window=60.0
    )

    assert await a.allow("10.0.0.1") is True
    assert await a.allow("10.0.0.1") is True
    assert await b.allow("10.0.0.1") is True
    assert await b.allow("10.0.0.1") is False
    assert a.fallbacks == 0 and b.fallbacks == 0

    await a.aclose()
    await b.aclose()


@requires_redis
async def test_redis_isolates_keys(redis_prefix) -> None:
    limiter = RedisRateLimiter(
        RedisClient(REDIS_URL, prefix=redis_prefix), limit=1, window=60.0
    )

    assert await limiter.allow("A") is True
    assert await limiter.allow("A") is False
    assert await limiter.allow("B") is True

    await limiter.aclose()
