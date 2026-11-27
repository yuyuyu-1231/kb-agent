"""app/infra/rate_limit.py — 限流实现：进程内 / Redis。

## 为什么单独抽一个文件

限流以前写在 `app/api/auth.py` 里，和"口令校验"混在一起。
两者其实是**两件事**：

    口令校验：只依赖配置，纯函数
    限流：有状态，而且状态存在哪（进程内存 / Redis）是部署决策

把有状态的部分抽出来之后，`auth.py` 只剩 ASGI 协议处理，
换后端不用碰中间件；以后要给 `/qa/ask` 单独限流，
也能直接复用这里的实现，不用复制一遍 Lua。

## 两个实现的关系

    ProcessRateLimiter   deque 存时间戳，单进程精确，测试和本地默认
    RedisRateLimiter     ZSET + Lua，多进程共享，部署时用

接口完全一致（`async def allow(key) -> bool`），工厂按配置选一个。
这个套路和 `app/infra/db_stores.py` 的 SQLite / MySQL 双实现同源：
**接口一致，实现各写一份**，不在一个类里到处 if。

## 为什么 allow 是 async

进程内实现本来是同步的，改成 async 是为了让中间件只有一条调用路径：

    if not await self.limiter.allow(ip): 429

否则中间件要 `if isinstance(...)` 或者 `inspect.iscoroutine` 判断，
多一个分支就多一种线上和测试走不同代码的可能。

## 降级

Redis 出问题时**回退到进程内限流**，不是放行：

    放行 = 把按量计费的 LLM 接口裸露出去，账单不可控
    回退 = 多进程额度重新变成 N 倍，但至少有上限

代价是降级瞬间本地计数器是空的，最坏情况多放行 `limit` 次。
这是有意识的取舍，写在 `/health` 的 detail 里，不藏着。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Protocol, runtime_checkable

from app.infra.redis_client import RedisClient


# --------------------------------------------------------------------------- #
# Lua：滑动窗口
# --------------------------------------------------------------------------- #

# 为什么必须用脚本，而不是在 Python 里拼 ZREMRANGEBYSCORE / ZCARD / ZADD：
#
# 1. 三步之间有竞态。A 读到 ZCARD=19（没满），B 也读到 19，然后都 ZADD，
#    实际放行了 21 次。Lua 在 Redis 里是单线程原子执行的，中间不会被插队。
# 2. 时间必须取 **Redis 服务器** 的 TIME。多 worker 分布在多台机器上时，
#    客户端时钟会漂移；漂 2 秒就足以让一台机器多放行一批请求，
#    或者刚重置的窗口被另一台机器的"未来时间戳"直接打满。
# 3. ZSET 的成员必须唯一。同一毫秒、同一个 IP 的两次请求如果成员相同，
#    后一次会覆盖前一次，计数少 1 —— 攻击者只要并发够高就能绕过。
#    所以成员用 "毫秒时间戳:uuid"，uuid 由调用方生成。
#
# 返回 1 = 放行，0 = 拒绝。
_LUA_SLIDING_WINDOW = """
local key    = KEYS[1]
local window = tonumber(ARGV[1])   -- 窗口长度，毫秒
local limit  = tonumber(ARGV[2])   -- 窗口内上限
local uid    = ARGV[3]             -- 唯一后缀

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

-- 淘汰窗口外的记录。score 就是时间戳，range 用 0 到 now-window。
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)

if redis.call('ZCARD', key) >= limit then
    return 0
end

redis.call('ZADD', key, now, tostring(now) .. ':' .. uid)

-- 每次放行都重设 TTL。所有成员的时间戳都 <= now，
-- 所以它们在 now+window 之前一定已经出窗口，提前过期不会造成早复位。
redis.call('PEXPIRE', key, window)
return 1
"""


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #

@runtime_checkable
class RateLimiter(Protocol):
    """中间件只依赖这三样东西。"""

    backend: str
    limit: int
    window: float

    async def allow(self, key: str) -> bool: ...

    async def startup(self) -> bool: ...

    async def aclose(self) -> None: ...

    def stats(self) -> dict[str, Any]: ...


# --------------------------------------------------------------------------- #
# 进程内实现
# --------------------------------------------------------------------------- #

class ProcessRateLimiter:
    """滑动窗口限流：同一个 key 在 window 秒内最多 limit 次。

    用 deque 存时间戳而不是"计数 + 定时重置"，是因为固定窗口有边界问题：
    第 59 秒打满 60 次、第 61 秒又能打 60 次，实际是 2 秒内 120 次。

    代价：状态在进程内存里。多 worker 时每个进程各算各的，额度 = 配置 × worker 数。
    这是 `RATE_LIMIT_BACKEND=process` 的已知边界，启动时会打警告。
    """

    backend = "process"

    def __init__(self, limit: int, window: float = 60.0) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    async def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self._hits[key]

        # 丢掉窗口外的旧记录
        while q and now - q[0] >= self.window:
            q.popleft()

        if len(q) >= self.limit:
            return False

        q.append(now)

        # 粗粒度清理：字典太大时扫一遍，删掉已经空掉的 key。
        # 不做的话，每个来过的 IP 都会永久留一个空 deque。
        if len(self._hits) > 2048:
            for k in [k for k, v in self._hits.items() if not v]:
                del self._hits[k]

        return True

    async def startup(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    def stats(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "limit": self.limit,
            "window": self.window,
            "keys": len(self._hits),
        }


# --------------------------------------------------------------------------- #
# Redis 实现
# --------------------------------------------------------------------------- #

class RedisRateLimiter:
    """跨进程滑动窗口。状态在 Redis，进程重启不清零。

    `fallback` 是同一个 limit/window 的进程内实现：Redis 一旦超时/断开，
    本次请求立刻改走本地计数，不让用户等，也不完全放开。
    """

    backend = "redis"

    def __init__(
        self,
        redis: RedisClient,
        limit: int,
        window: float = 60.0,
        *,
        fallback: ProcessRateLimiter | None = None,
    ) -> None:
        self._redis = redis
        self.limit = limit
        self.window = window
        self._fallback = fallback or ProcessRateLimiter(limit, window)
        self._window_ms = int(window * 1000)

        self._ready = False
        self._fallbacks = 0
        self._warned = False

    # ---------------------------------------------------------------- 生命周期

    async def startup(self) -> bool:
        self._ready = await self._redis.startup()
        if self._ready:
            print(
                f"[AUTH] 限流后端=redis（{_mask_url(self._redis.url)}），"
                f"{self.limit} 次/{int(self.window)} 秒/键"
            )
        else:
            print(
                f"[WARN] Redis 不可用（{self._redis.error}），"
                f"限流降级为进程内：多 worker 时额度会变成配置值的 N 倍"
            )
        return self._ready

    async def aclose(self) -> None:
        await self._redis.close()

    # ---------------------------------------------------------------- 判定

    async def allow(self, key: str) -> bool:
        try:
            allowed = await asyncio.wait_for(
                self._redis.client.eval(
                    _LUA_SLIDING_WINDOW,
                    1,
                    self._redis.key("rl", key),
                    self._window_ms,
                    self.limit,
                    uuid.uuid4().hex,
                ),
                timeout=self._redis.timeout,
            )
            return bool(allowed)
        except Exception as exc:  # noqa: BLE001 - 超时/断连/脚本错误统一降级
            self._degrade(exc)
            return await self._fallback.allow(key)

    def _degrade(self, exc: Exception) -> None:
        """记录降级次数，只在第一次和每 1000 次打日志。

        为什么不每次打：Redis 挂掉时每个请求都会失败，
        逐条打印会把日志刷爆，真正有用的启动信息反而被淹掉。
        """
        self._fallbacks += 1
        if not self._warned:
            self._warned = True
            print(
                f"[WARN] Redis 限流失败，本次及后续请求回退进程内："
                f"{type(exc).__name__}: {exc}"
            )
        elif self._fallbacks % 1000 == 0:
            print(f"[WARN] Redis 限流已降级 {self._fallbacks} 次")

    # ---------------------------------------------------------------- 状态

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def fallbacks(self) -> int:
        return self._fallbacks

    def stats(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "limit": self.limit,
            "window": self.window,
            "ready": self._ready,
            "fallbacks": self._fallbacks,
        }


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #

def build_rate_limiter(
    *,
    limit: int,
    window: float = 60.0,
    backend: str = "process",
    redis_url: str = "",
    prefix: str = "kb",
    timeout: float = 0.5,
) -> RateLimiter:
    """按配置返回限流实现。缺省进程内 —— 和 `DB_BACKEND` 缺省 sqlite 同理：

    200+ 个测试和本地开发不能依赖一个必须起容器的服务。
    """
    backend = (backend or "process").strip().lower()

    if backend == "redis":
        if not redis_url:
            print(
                "[WARN] RATE_LIMIT_BACKEND=redis 但 REDIS_URL 为空，"
                "已回退进程内限流"
            )
            return ProcessRateLimiter(limit, window)

        return RedisRateLimiter(
            RedisClient(redis_url, prefix=prefix, timeout=timeout),
            limit,
            window,
            fallback=ProcessRateLimiter(limit, window),
        )

    if backend != "process":
        print(f"[WARN] 未知的 RATE_LIMIT_BACKEND={backend}，已回退进程内限流")

    return ProcessRateLimiter(limit, window)


def _mask_url(url: str) -> str:
    """日志里不能出现密码。

    `redis://:pass@host:6379/0` → `redis://:***@host:6379/0`
    用 rsplit 而不是正则：URL 里只有最后一个 @ 是分隔符，
    密码本身可能含 @。
    """
    if "@" not in url:
        return url
    head, _, tail = url.rpartition("@")
    scheme, sep, _ = head.partition("://")
    if not sep:
        return f"***@{tail}"
    return f"{scheme}://:***@{tail}"
