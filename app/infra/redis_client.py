"""app/infra/redis_client.py — Redis 连接封装。

## 这个文件只干四件事

    建连接（懒） → 探活 → 打 key 前缀 → 关掉

不含任何业务语义。限流的算法在 `app/infra/rate_limit.py`，
以后要加缓存/分布式锁，也复用这里的连接，不再各建一个。

## 为什么懒连接

`create_app()` 是同步函数，在模块 import 阶段就可能被调用；
而 `redis.asyncio.Redis` 的连接池绑定事件循环。在同步阶段 await 不了，
在 import 阶段建连还可能绑到错误的 loop 上。

所以这里只保存 url，第一次真正用到时才 `Redis.from_url(...)`。
`from_url` 本身不建 TCP 连接（第一次命令才建），所以它是安全的。

## 为什么超时要短

限流在**每个请求的入口**，属于热路径。Redis 卡住时，
socket_timeout 是 3 秒的话，每个请求都要先等 3 秒才降级 ——
这比限流失效严重得多。

默认 0.5 秒：超过这个时间，本地回环早该返回了；
真连不上就立刻走进程内降级，把延迟还给用户。

## 为什么 decode_responses=True

限流脚本返回的是整数，缓存的 JSON 是字符串。
不解码的话每个调用点都要 `.decode()`，到处是重复代码。
代价是存二进制（比如 embedding 的 float32）需要自己编码 —— 那种场景
用 `bytes` 专用方法，不走这个默认连接。
"""

from __future__ import annotations

from typing import Any


class RedisUnavailable(RuntimeError):
    """Redis 连不上 / 超时 / 命令失败。

    调用方（限流器）据此决定降级，而不是把异常抛给用户。
    """


class RedisClient:
    """一个进程一个实例，内部持有连接池。"""

    def __init__(
        self,
        url: str,
        *,
        prefix: str = "kb",
        timeout: float = 0.5,
    ) -> None:
        self.url = url
        self.prefix = prefix
        self.timeout = timeout

        self._client: Any = None
        self._ready = False
        self._error = ""

    @classmethod
    def from_settings(cls, settings: Any) -> "RedisClient":
        return cls(
            settings.redis_url,
            prefix=settings.redis_prefix,
            timeout=settings.redis_timeout,
        )

    # ---------------------------------------------------------------- 连接

    @property
    def client(self) -> Any:
        """懒建客户端。第一次访问才 import redis ——

        进程内限流模式下即使没装 redis 包，服务也能起来。
        （requirements 里已经声明了，但"能不 import 就不 import"
        让本地开发和单测少一条隐式依赖。）
        """
        if self._client is None:
            try:
                from redis.asyncio import Redis
            except ImportError as exc:  # pragma: no cover - 依赖已固定
                raise RedisUnavailable(
                    "未安装 redis 包：pip install 'redis>=5,<7'"
                ) from exc

            self._client = Redis.from_url(
                self.url,
                encoding="utf-8",
                decode_responses=True,
                socket_timeout=self.timeout,
                socket_connect_timeout=self.timeout,
                health_check_interval=30,
            )
        return self._client

    def key(self, *parts: str) -> str:
        """拼一个带命名空间的 key。

        `kb:rl:10.0.0.1` —— 前缀的作用不是好看，是让"清空测试数据"
        和"区分环境（kb / kb_staging）"能按前缀批量处理，
        而不是记住所有 key 的写法。
        """
        return ":".join([self.prefix, *[str(p) for p in parts]])

    # ---------------------------------------------------------------- 生命周期

    async def startup(self) -> bool:
        """探活。返回是否可用，**不抛异常**。

        启动时连不上不是"进程该死"的理由 —— 和 Qdrant / MySQL 的
        降级策略保持一致：服务照常起，/health 报 degraded，
        限流自动回退到进程内实现。
        """
        try:
            await self.client.ping()
        except Exception as exc:  # noqa: BLE001
            self._ready = False
            self._error = f"{type(exc).__name__}: {exc}"
            return False

        self._ready = True
        self._error = ""
        return True

    async def close(self) -> None:
        if self._client is None:
            return
        try:
            await self._client.aclose()
        except Exception:  # noqa: BLE001 - 关闭失败不影响进程退出
            pass
        finally:
            self._client = None
            self._ready = False

    # ---------------------------------------------------------------- 状态

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def error(self) -> str:
        return self._error
