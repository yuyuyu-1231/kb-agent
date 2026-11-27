"""最小 ASGI 应用，专供限流的「多 worker」验证。

## 为什么不直接用 `app.main:app`

真实 app 的 lifespan 会加载 BGE 模型 + 连 Qdrant。起 2 个 worker 就是
600MB+ 内存，而且跟限流毫无关系。这里只需要一个"被中间件包住的 200"。

## 为什么 window=3600

默认 60 秒窗口。测试期间跨过窗口边界计数会清零，结论就不可靠。
放大到 1 小时，保证所有请求落在同一窗口内。

## 为什么限流器从环境变量建

这个文件是 `scripts/verify_rate_limit.py` 的被测对象，
需要在不改代码的前提下切换 `process` / `redis` 两种后端：

    RATE_LIMIT_BACKEND=redis REDIS_URL=redis://127.0.0.1:6379/0 \
        python -m uvicorn scripts.rl_min_app:app --port 8901 --workers 2

用法：
    python -m uvicorn scripts.rl_min_app:app --port 8901 --workers 2
"""

import os

from app.api.auth import AccessControl
from app.infra.rate_limit import build_rate_limiter

_WINDOW = 3600.0
_LIMIT = int(os.getenv("RL_LIMIT", "20"))


async def _echo(scope, receive, send):
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain; charset=utf-8")],
        }
    )
    await send({"type": "http.response.body", "body": b"ok"})


app = AccessControl(
    _echo,
    token=os.getenv("RL_TOKEN", "rl-worker-test"),
    rate_limit_per_minute=_LIMIT,
    window=_WINDOW,
    limiter=build_rate_limiter(
        limit=_LIMIT,
        window=_WINDOW,
        backend=os.getenv("RATE_LIMIT_BACKEND", "process"),
        redis_url=os.getenv("REDIS_URL", ""),
        prefix=os.getenv("REDIS_PREFIX", "kb"),
        timeout=float(os.getenv("REDIS_TIMEOUT", "0.5")),
    ),
)
