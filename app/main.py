"""app/main.py — FastAPI 应用装配。

三件事：lifespan 建单例、注册路由、挂载静态资源。

## 为什么用 lifespan 而不是模块级全局变量

模块级 `loop = AgentLoop(...)` 会在 import 时就创建
（也就是 pytest 收集测试的瞬间就会加载 BGE 模型并连 Qdrant）。
lifespan 只在真正 `uvicorn` 启动时执行，测试里可以完全不触发。

## 为什么用 create_app() 工厂

测试要一个干净的实例，`create_app()` 每次返回新的 app，
互不干扰。模块级 `app = create_app()` 只是给 uvicorn 用的默认入口。

## 单例的生命周期

    Embedder       加载一次 BGE 模型（几百 MB），进程内复用
    QdrantStore    一个连接池
    Retriever      无状态，包了上面两个
    TicketStore    无状态（短连接）
    SessionMemory  无状态（短连接）
    AgentLoop      无状态（Guard/Tracer 都在 run() 内新建）

所以并发请求安全 —— 这是 AgentLoop 设计时就有意为之的。
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import documents, health, qa
# 用别名：lifespan 里有个局部变量也叫 tickets（工单存储实例），
# 同名会让「tickets.router 还是个 store」这种误读发生。
from app.api import tickets as tickets_api
from app.api.auth import AccessControl
from app.core.config import PROJECT_ROOT, get_settings
from app.infra.db_stores import build_memory, build_ticket_store, init_backend
from app.infra.embedding import Embedder
from app.infra.llm import OpenAILLMClient
from app.infra.qdrant import QdrantStore
from app.infra.rate_limit import build_rate_limiter
from app.mcp.bind import bind_sources
from app.services.retrieval import Retriever
from app.services.rerank import Reranker
from app.tools.knowledge import register_knowledge_tools
from app.tools.misc import register_misc_tools
from app.tools.ticket import register_ticket_tools
from harness.context import split_into_turns
from harness.loop import AgentLoop
from harness.tools import ToolRegistry

# app/main.py -> app -> static
STATIC_DIR = Path(__file__).resolve().parent / "static"


async def _auto_ingest(settings, embedder, store) -> None:
    """collection 为空时，把 data/corpus 下的 PDF 全部入库。

    为什么需要：docker compose 新建的 Qdrant volume 是空的。
    没有这一步，容器起来了但知识库 0 个 chunk，所有问答都会降级。

    幂等性：先查 count()，>0 就直接返回。
    所以重启容器不会重复入库。

    用环境变量控制：本地开发时不想要这个行为（习惯手动跑脚本）。
    """
    if os.getenv("AUTO_INGEST", "").lower() not in ("1", "true", "yes"):
        return

    try:
        if await store.count() > 0:
            return
    except Exception as exc:  # noqa: BLE001
        print(f"[AUTO_INGEST] 查 count 失败，跳过：{type(exc).__name__}")
        return

    corpus = Path(settings.data_dir) / "corpus"
    pdfs = sorted(corpus.glob("*.pdf"))
    if not pdfs:
        print(f"[AUTO_INGEST] {corpus} 下没有 PDF，跳过")
        return

    from app.services.ingest import parse_pdf

    for pdf in pdfs:
        try:
            chunks, _ = await asyncio.to_thread(
                parse_pdf,
                pdf,
                chunk_size=settings.chunk_size,
                overlap=settings.chunk_overlap,
            )
            if not chunks:
                print(f"[AUTO_INGEST] {pdf.name}: 没提取到文本，跳过")
                continue
            vectors = await embedder.embed_passages([c["text"] for c in chunks])
            await store.delete_document(pdf.stem)
            await store.upsert_chunks(
                doc_id=pdf.stem,
                doc_name=pdf.name,
                chunks=chunks,
                vectors=vectors,
            )
            print(f"[AUTO_INGEST] {pdf.name}: {len(chunks)} chunks")
        except Exception as exc:  # noqa: BLE001 - 单个文档失败不该阻塞启动
            print(f"[AUTO_INGEST] {pdf.name} 失败：{type(exc).__name__}: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时建单例，关闭时清理。"""
    settings = get_settings()

    # 限流后端探活。失败不阻止启动：RedisRateLimiter 会自动回退到进程内，
    # /health 报 degraded。这和 Qdrant / MySQL 的降级策略是同一条原则：
    # “依赖不可用”不是“进程该死”的理由。
    limiter = getattr(app.state, "rate_limiter", None)
    app.state.rate_limiter_ready = (
        await limiter.startup() if limiter is not None else True
    )

    embedder = Embedder.from_settings(settings)
    vector_store = QdrantStore.from_settings(settings)

    # 重排器：只在 RERANK_ENABLED=true 时构造。
    #
    # 构造本身不加载模型（Reranker 内部是懒加载 + 锁），所以这里不会拖慢启动；
    # 真正的模型加载发生在第一次 search() 里的 rerank()。
    # 但首次请求会因此多等几秒（下 570MB + 初始化 ONNX），
    # 所以给 /health 加了一个 RERANK_WARMUP 开关（见 docs/RERANK.md）。
    reranker = Reranker.from_settings(settings) if settings.rerank_enabled else None
    if reranker is not None:
        print(
            f"[RERANK] 已启用：{settings.rerank_model}，"
            f"召回 {settings.rerank_candidates} 条→重排取 top_k，"
            f"分差阈值 {settings.rerank_gap_threshold or '不启用（全量重排）'}"
        )

    # 依赖不可用不应该让**进程**起不来。
    #
    # 实测踩过：Docker Desktop 隔夜退出，Qdrant 连不上，
    # `await ensure_collection()` 直接抛 —— FastAPI lifespan 失败 →
    # 整个服务退出 → 前端连页面都打不开，用户看到的是“拒绝连接”。
    #
    # 降级启动：/health 报 degraded，业务接口返回明确错误，
    # 至少页面能打开、能看到“知识库不可用”而不是一片空白。
    store_ready = True
    store_error = ""
    try:
        await vector_store.ensure_collection()
    except Exception as exc:  # noqa: BLE001
        store_ready = False
        store_error = f"{type(exc).__name__}: {exc}"
        print(f"[WARN] Qdrant 不可用，降级启动：{store_error}")

    # 容器首次启动时 Qdrant 是空的，自动把 corpus 里的 PDF 入进去
    if store_ready:
        await _auto_ingest(settings, embedder, vector_store)

    retriever = Retriever.from_infra(
        embedder,
        vector_store,
        reranker=reranker,
        rerank_enabled=settings.rerank_enabled,
        rerank_candidates=settings.rerank_candidates,
        # 配置里 0.0 表示“不启用部分重排”，转成 None 让 Reranker 走全量路径。
        # 不能直接传 0.0：那会让 min(gaps) > 0 永远成立，每次都跳过重排。
        rerank_gap_threshold=settings.rerank_gap_threshold or None,
        # 混合检索：默认开（HYBRID_ENABLED=false 可关）。
        # BM25 索引在第一次检索时才建（懒加载 + count 变化时重建），
        # 所以这里不会拖慢启动。
        hybrid_enabled=settings.hybrid_enabled,
        hybrid_alpha=settings.hybrid_alpha,
        hybrid_candidates=settings.hybrid_candidates,
    )

    # 存储后端：sqlite（默认）| mysql，靠 DB_BACKEND 切换。
    #
    # init_backend 会建表，并把 backend 返回来复用——不能在这里再调一次
    # build_backend，否则 MySQL 会多出一个连接池。
    # 第二个返回值是“就绪”：建表失败不阻止启动，只让 /health 报 degraded。
    db_backend, db_ready = init_backend(settings)
    tickets = build_ticket_store(settings, db_backend)
    memory = build_memory(settings, db_backend)

    registry = ToolRegistry()
    register_knowledge_tools(registry, retriever)
    register_ticket_tools(registry, tickets)
    register_misc_tools(registry)

    # ---- MCP 外部工具源（可选）----
    #
    # 为什么在这里接：注册表已经建好、AgentLoop 还没建。
    # AgentLoop 构造后再注册工具，schemas() 已经发给模型了。
    #
    # 为什么用 AsyncExitStack：每个 source 是一个 async context manager，
    # 对应一个子进程；退出时后进先出地关，顺序不会错。
    # 单个 server 连不上只跳过，不影响本地工具和服务启动。
    mcp_stack = AsyncExitStack()
    mcp_sources = []
    if settings.mcp_enabled and settings.mcp_servers:
        # 局部 import：主镜像默认不装 mcp（见 requirements-mcp.txt），
        # 顶层 import 会让 `docker compose up` 直接 ImportError，
        # 连带把 Qdrant/Redis 都拖不下水 —— 没有外部工具不该是致命错误。
        try:
            from app.infra.mcp_client import stdio_tool_source
        except ImportError as exc:
            print(
                "[WARN] MCP_ENABLED=true 但未安装 mcp 依赖，已跳过："
                f"{exc}。先 pip install -r requirements-mcp.txt"
            )
        else:
            for cfg in settings.mcp_servers:
                alias = str(cfg.get("alias") or "").strip()
                if not alias:
                    print("[WARN] MCP_SERVERS 有一条缺 alias，已跳过")
                    continue
                try:
                    source = await mcp_stack.enter_async_context(
                        stdio_tool_source(
                            alias,
                            # 缺省用当前解释器：容器/venv 里的 python 才是装了依赖的那个
                            command=str(cfg.get("command") or sys.executable),
                            args=[str(a) for a in (cfg.get("args") or [])],
                            env=cfg.get("env") or None,
                            cwd=cfg.get("cwd") or PROJECT_ROOT,
                            call_timeout=settings.mcp_tool_timeout,
                        )
                    )
                    mcp_sources.append(source)
                except Exception as exc:  # noqa: BLE001 - 外部依赖，失败跳过
                    print(
                        f"[WARN] MCP server '{alias}' 连接失败，已跳过："
                        f"{type(exc).__name__}: {exc}"
                    )

            allowlists = {
                str(c.get("alias")): {str(x) for x in (c.get("allowlist") or [])}
                for c in settings.mcp_servers
                if c.get("allowlist")
            }
            bound = await bind_sources(
                registry,
                mcp_sources,
                allowlists=allowlists,
                timeout=settings.mcp_tool_timeout,
            )
            print(
                f"[MCP] 挂载 {len(bound)} 个外部工具："
                f"{', '.join(s.name for s in bound) or '无'}"
            )

    llm = OpenAILLMClient.from_settings(settings)
    
    # ---- 建单后的上下文回填 ----
    #
    # 工单在工具层创建，那一刻拿不到 session_id（工具签名里没有这个参数，
    # 模型也不知道），更拿不到会话历史。所以由 loop 在建单成功后
    # 把两个 id 一起交出来，在这里回填一份「客服能直接看的前情提要」。
    #
    # 为什么异步：摘要要调一次 LLM，同步做会把建单路径（本就 8.5s）
    # 再拖 2-3 秒。摘要是辅助信息，晚几秒生成不影响工单可用性。
    #
    # 为什么失败静默：上下文快照只是让客服少问几句，
    # 它失败既不该阻止工单创建，也不该让用户看到错误。
    async def _backfill_ticket_context(ticket_id: str, session_id: str) -> None:
        try:
            history = await asyncio.to_thread(memory.load, session_id)
            if not history:
                return
    
            # 只取最近 6 轮，每条截断 200 字：
            # 摘要调用本身也要控长度，否则为了省一次追问多烧几千 token。
            turns = split_into_turns(history)[-6:]
            lines: list[str] = []
            for turn in turns:
                for msg in turn:
                    role = msg.get("role")
                    text = str(msg.get("content") or "").strip()
                    if role in ("user", "assistant") and text:
                        lines.append(f"{role}: {text[:200]}")
            if not lines:
                return
    
            resp = await llm.chat([
                {
                    "role": "user",
                    "content": (
                        "把下面的客服对话压成 3-5 行，只保留四类信息：\n"
                        "1) 用户是谁（如果提到）\n"
                        "2) 用户想解决什么\n"
                        "3) 已经确认的事实\n"
                        "4) 还没解决的点\n"
                        "不要评价，不要加建议，不要复述制度原文。\n\n"
                        + "\n".join(lines)
                    ),
                }
            ])
            summary = (resp.content or "").strip()
            if summary:
                await asyncio.to_thread(
                    tickets.update_context, ticket_id, session_id, summary
                )
        except Exception as exc:  # noqa: BLE001 - 辅助信息，不能影响主流程
            # 必须留痕。完全静默的话，「功能没生效」和「功能正常但没数据」
            # 在日志上长得一模一样 —— 这正是首轮建单回填失效能漏过
            # 264 个测试的原因（CodeReview 2026-12-10）。
            print(f"[WARN] 工单上下文回填失败 ticket={ticket_id}: "
                  f"{type(exc).__name__}: {exc}")
    
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        memory=memory,
        trace_dir=settings.trace_dir,
        artifact_dir=settings.artifact_dir,
        max_steps=settings.max_steps,
        token_budget=settings.token_budget,
        # 以前这个配置只存在于 .env，没真正接进 ContextManager（默认值恰好相同，
        # 所以改 .env 不生效也看不出来）。写内核文档时发现并接上。
        tool_result_max_chars=settings.tool_result_max_chars,
        on_ticket_created=_backfill_ticket_context,
    )

    app.state.settings = settings
    app.state.store_ready = store_ready
    app.state.store_error = store_error
    # 存储层状态：db_ready=False 时 /health 报 degraded，但服务照常可用
    app.state.db_ready = db_ready
    app.state.db_backend = settings.db_backend
    app.state.embedder = embedder
    app.state.vector_store = vector_store
    app.state.retriever = retriever
    app.state.reranker = reranker
    app.state.ticket_store = tickets
    app.state.memory = memory
    app.state.loop = loop
    app.state.mcp_sources = mcp_sources

    yield

    # 先等后台回填跑完，再关 llm。
    # 顺序反了的话，正在 await 的摘要任务会撞上已关闭的 httpx client，
    # 抛 “client has been closed” 然后被吞掉 —— 摘要静默丢失且无日志。
    await loop.aclose(timeout=5.0)
    await llm.aclose()
    await vector_store.close()
    if limiter is not None:
        await limiter.aclose()
    # 关闭 MCP 子进程（后进先出）。失败不影响退出。
    await mcp_stack.aclose()


def create_app(
    *,
    access_token: str | None = None,
    rate_limit_per_minute: int | None = None,
    rate_limit_backend: str | None = None,
) -> FastAPI:
    """建一个应用实例。

    三个参数显式传入时覆盖 .env 同名配置：测试里
    `create_app(access_token="secret")` 就能验鉴权，不用 monkeypatch 环境变量；
    `create_app(access_token="")` 则把鉴权关掉，让与鉴权无关的测试不被干扰。

    `rate_limit_backend` 同理：测试默认走进程内，不需要起 Redis。
    """
    settings = get_settings()
    token = settings.access_token if access_token is None else access_token
    limit = (
        settings.rate_limit_per_minute
        if rate_limit_per_minute is None
        else rate_limit_per_minute
    )
    backend = (
        settings.rate_limit_backend
        if rate_limit_backend is None
        else rate_limit_backend
    )

    app = FastAPI(
        title="kb-agent",
        version="0.1.0",
        description="企业知识库 Agent：检索 + 引用 + 低置信度转工单",
        lifespan=lifespan,
    )

    # 顺序有讲究：Starlette 是「后添加的在外层」。
    #
    # 访问控制加在 CORS **之前** → 运行时 CORS 在外层包住它，
    # 401/429 响应也会带上 CORS 头。反过来（鉴权在外层）的话，
    # 浏览器只会报 “CORS error”，看不到真实的 401，排查会绕远路。
    # 另外 CORS 的预检 OPTIONS 由外层直接应答，不会打到鉴权上。

    # 限流器在 create_app 里建（Redis 客户端是懒连接的，这里不产生 IO），
    # 真正的 ping 在 lifespan 里做 —— 中间件实例化早于 lifespan，
    # 在同步阶段 await 不了任何东西。
    limiter = build_rate_limiter(
        limit=limit,
        backend=backend,
        redis_url=settings.redis_url,
        prefix=settings.redis_prefix,
        timeout=settings.redis_timeout,
    )
    app.state.rate_limiter = limiter
    # process 后端不存在“未就绪”；redis 要等 lifespan 探活后才算确定。
    app.state.rate_limiter_ready = limiter.backend != "redis"

    # 用 limiter.backend 而不是配置里的 backend：
    # 配了 redis 但 REDIS_URL 为空时工厂会回退到 process，
    # 这时“额度 × N”的警告必须照打。
    _warn_if_multi_worker(token, limiter.backend)

    app.add_middleware(
        AccessControl,
        token=token,
        rate_limit_per_minute=limit,
        limiter=limiter,
    )

    # 开发期放宽：前端可能从 localhost 的任意端口访问（Live Server / file://）。
    # 生产部署时前端和 API 同源，这条中间件应当删掉。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health.router)
    app.include_router(documents.router)
    app.include_router(qa.router)
    app.include_router(tickets_api.router)

    # 静态资源：前端是单文件 HTML，零构建。
    # mount 必须在路由之后：先匹配具体路由，剩下的才落到静态目录。
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            """返回单页应用。不进 OpenAPI 文档 —— 它不是 API。"""
            return FileResponse(STATIC_DIR / "index.html")

    return app


def _warn_if_multi_worker(token: str, backend: str = "process") -> None:
    """进程内限流 + 多 worker 时提醒：额度会变成 N 倍。

    ## 为什么要这个

    `ProcessRateLimiter` 的计数存在**进程内存**里。`uvicorn --workers 4` 就是 4 个
    独立进程，各自算 20 次/分钟 —— 实际额度变成 80。

    实测（2026-11-13，`scripts/verify_rate_limit.py`）：
        1 worker  100 次请求 → 200 × 20，429 × 80
        2 workers 100 次请求 → 200 × 40，429 × 60
    精确 2 倍。

    ## 为什么不直接改成 Redis

    v2 已经支持了：`RATE_LIMIT_BACKEND=redis` 走 ZSET + Lua 的跨进程滑窗。
    但**默认仍是 process** —— 本地开发和 200+ 个测试不能依赖容器。
    所以这条警告保留：只有真的用进程内计数、又开了多 worker 时才打。
    已经切到 Redis 的部署不该再被这条噪音骚扰。

    `WEB_CONCURRENCY` 是 uvicorn/gunicorn 在多 worker 时设置的环境变量。
    """
    if not token:
        return
    if backend != "process":
        # 已经是 Redis 后端：多进程共享计数，额度不会放大，不该再告警。
        return
    try:
        workers = int(os.getenv("WEB_CONCURRENCY", "1") or 1)
    except ValueError:
        workers = 1
    if workers > 1:
        print(
            f"[WARN] 检测到 {workers} 个 worker：限流状态在进程内，"
            f"实际额度会变成配置值的 {workers} 倍。"
            f"要精确控频请设 RATE_LIMIT_BACKEND=redis。"
        )


app = create_app()
