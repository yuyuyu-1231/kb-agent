"""app/api/health.py — 健康检查。

**永远返回 200**，把依赖状态放在 body 里。

为什么不用 503：编排系统（K8s / Docker healthcheck）用状态码决定
"要不要摘掉这个实例"。健康检查的语义是"进程还活着"，
依赖临时不可用不等于进程该死 —— 返回 503 会让编排系统杀掉所有副本，
把一次 Qdrant 抖动放大成一次全站故障。

真正要报警的是 body 里的数字（chunks 掉到 0 说明索引没了）。

三个计数都在这里暴露，是为了让"部署完到底成没成功"一眼可见：
- chunks：知识库里有几块（0 说明没入库）
- tickets：工单表有几条
- sessions：会话表有几条
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_memory, get_retriever, get_ticket_store
from app.models.schemas import HealthResponse
from app.services.retrieval import Retriever
from app.services.ticket import TicketStore
from harness.memory import SessionMemory

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse, summary="健康检查")
async def health(
    request: Request,
    retriever: Retriever = Depends(get_retriever),
    tickets: TicketStore = Depends(get_ticket_store),
    memory: SessionMemory = Depends(get_memory),
) -> HealthResponse:
    # SQLite 是同步库，丢线程池避免阻塞事件循环
    ticket_stats, session_stats = await asyncio.gather(
        asyncio.to_thread(tickets.stats),
        asyncio.to_thread(memory.stats),
    )

    # 存储层状态：
    # 1) 启动时建表成功与否（app.state.db_ready）
    # 2) stats() 里探到的错误（MySQL 实现失败时不抛，返回 _error）
    #
    # 为什么不在这里真连一次库：stats() 已经代它探过了，
    # 多探一次只会让 /health 变慢（前端每 15 秒轮询一次）。
    db_ready = bool(getattr(request.app.state, "db_ready", True))
    db_backend = getattr(request.app.state, "db_backend", "sqlite") or "sqlite"
    if "_error" in ticket_stats or "_error" in session_stats:
        db_ready = False

    # 每次健康检查都**真实探一次**，不缓存“启动时失败”这个结论。
    #
    # 为什么必须实时探：Qdrant 可能在服务启动后才恢复。
    # 之前按启动状态缓存，导致“Docker 晚了几秒，/health 就永远 degraded”。
    #
    # 为什么加 3 秒超时：客户端本身 timeout=30s，
    # 不加超时的话 Qdrant 挂掉时每次 /health 都要卡 30 秒，
    # 前端轮询会堆积。3 秒足够本地 Qdrant 应答。
    chunks = 0
    detail = ""
    try:
        chunks = await asyncio.wait_for(retriever.store.count(), timeout=3.0)
        ready = True
    except Exception as exc:  # noqa: BLE001 - 超时 / 连接拒绝 / 服务异常
        ready = False
        detail = f"向量库不可用：{type(exc).__name__}"

    # 把两类问题拼进 detail：前端只展示这一行，得能看出是哪个依赖坏了。
    # 不用新增字段，是因为 HealthResponse 的契约一旦改，
    # 前端和监控侧都要跟着改。
    problems: list[str] = []
    if not ready and detail:
        problems.append(detail)
    if not db_ready:
        problems.append(f"存储不可用（{db_backend}）")

    # 限流后端降级：Redis 熔了会自动回退进程内，服务照常，
    # 但多 worker 时额度会变成 N 倍 —— 这是运维必须知道的事，
    # 不能只默默写在日志里。
    limiter_ready = bool(getattr(request.app.state, "rate_limiter_ready", True))
    if not limiter_ready:
        problems.append("限流降级（Redis 不可用，已回退进程内）")

    return HealthResponse(
        status="ok" if (ready and db_ready) else "degraded",
        chunks=chunks,
        tickets=int(ticket_stats.get("total", 0)),
        sessions=int(session_stats.get("sessions", 0)),
        detail="；".join(problems),
    )
