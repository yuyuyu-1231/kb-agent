"""app/core/config.py — 配置读取。

用 pydantic-settings 从 .env 读配置，好处是：
1. 字段有类型，读错类型当场报错（而不是使用时才发现）
2. 有默认值，缺配置时能跑（而不是 KeyError）
3. IDE 能补全 settings.qdrant_url，不用记字符串键名

关于 .env 的路径：不能用相对路径 ".env"，因为那依赖"从哪个目录启动进程"。
PyCharm 里跑 pytest 的 cwd 是项目根，Docker 里可能是 /app，
用 __file__ 反推项目根目录才稳定。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

# app/core/config.py -> app/core -> app -> kb-agent（项目根）
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    """全部配置项。字段名与 .env 里的键对应（大小写不敏感）。"""

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",          # .env 里有多余的键不报错（比如从主项目复制过来的）
        case_sensitive=False,
    )

    # ---- LLM ----
    llm_base_url: str = "https://api.deepseek.com"
    llm_model_id: str = "deepseek-flash"
    llm_api_key: str = ""
    llm_temperature: float = 0.0
    llm_max_tokens: int = 2048

    # ---- Qdrant ----
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "kb_chunks"

    # ---- Embedding ----
    embed_model: str = "BAAI/bge-small-zh-v1.5"
    embed_dim: int = 512
    # BGE 中文模型的 query 侧前缀。passage 侧不加，加了反而降低效果。
    embed_query_instruction: str = "为这个句子生成表示以用于检索相关文章："

    # ---- 分块 ----
    chunk_size: int = 400
    chunk_overlap: int = 80

    # ---- Agent 内核 ----
    token_budget: int = 30000
    max_steps: int = 6
    token_estimate_cn: float = 1.0
    token_estimate_other: float = 0.3
    tool_timeout: float = 30.0
    tool_result_max_chars: int = 2000

    # ---- 访问控制 ----
    # 为空 = 不鉴权。本地开发/测试保持空，部署时在 .env 里设一个长口令。
    #
    # 为什么默认空而不是默认开：测试和本地开发不想背一个口令。
    # 代价是“忘配 = 裸奔”，所以启动时如果为空会打一行 WARN（见 app/api/auth.py）。
    access_token: str = ""
    # 每 IP 每分钟请求上限。只在 access_token 非空时生效 ——
    # 因为它是用来防“拿到口令之后滥用”和“暴力猜口令”的。
    rate_limit_per_minute: int = 60

    # ---- 限流后端 ----
    # process（默认）| redis
    #
    # 为什么默认必须是 process：和 DB_BACKEND 默认 sqlite 同理。
    # 200+ 个测试和本地开发不能依赖一个必须起容器的服务。
    # 部署时由 compose 里的 environment 显式覆盖成 redis。
    rate_limit_backend: str = "process"

    # Redis 连接。只在 rate_limit_backend=redis 时读取。
    redis_url: str = ""

    # ---------------------------------------------------------------- 重排
    # 默认关闭。开着的时候召回数从 top_k 提到 rerank_candidates，再逐条过 cross-encoder。
    # 2 核 2G 上全量重排会让 P95 涨 2 秒左右，所以默认关，做对照实验时再打开。
    rerank_enabled: bool = False
    rerank_model: str = "BAAI/bge-reranker-v2-m3-int8"
    # 召回候选数。20 是经验值：再多延迟涨得快，再少重排没意义。
    rerank_candidates: int = 20
    # 部分重排阈值。0.0 表示不启用（全部重排）；设成 0.05 时，
    # 相邻候选的向量分差全部大于 0.05 就跳过重排，直接返回向量顺序。
    rerank_gap_threshold: float = 0.0
    # key 前缀：限流键形如 `kb:rl:10.0.0.1`。
    # 区分用途/环境靠它，不要靠猜 key 的名字。
    redis_prefix: str = "kb"
    # 连接/读写超时（秒）。限流在请求入口，是热路径 ——
    # 宁可快速降级到进程内，也不要让每个请求多等几秒。
    redis_timeout: float = 0.5

    # ---------------------------------------------------------------- 混合检索
    # BM25 + 向量的线性融合。默认开启：两轮表格实验都指向“召回是瓶颈”，
    # 窄表 8 题答案覆盖 0.771 → 1.000，宽表 7 题 0.119 → 0.857（见 docs/HYBRID.md）。
    # 关掉的方式：HYBRID_ENABLED=false，行为退回改造前的纯向量。
    hybrid_enabled: bool = True
    # 向量分权重（剩下的是 BM25）。
    #
    # 为什么是 0.8 而不是 0.5：扫参结果（scripts/sweep_hybrid_alpha.py）显示
    #   alpha 0.6→0.8：主集 Recall@5 0.9688 → 0.9812，窄表 kp 0.875 → 0.917；
    #   alpha 0.9：窄表 kp 跌到 0.812、行绑定 0.375（BM25 开始把兄弟块顶进来）。
    # 也就是说 BM25 在这里是"纠偏"而不是"主导"：20% 的权重恰好能把
    # "P6/780 这种只出现一次的串"拉进 top-5，又不会掀掉向量的整体排序。
    hybrid_alpha: float = 0.8
    # 两路各取多少条候选去融合。
    #
    # 为什么是 40 而不是 20：候选池只有 20 时，"只在 BM25 里出现的候选没有向量分
    # （记 0）"这个不对称会吃亏；撑到 40 后主集 Recall@5 0.9750 → 0.9812，
    # 宽表行绑定 0.714 → 0.857。当前语料 88 chunk，40 条已覆盖一半。
    hybrid_candidates: int = 40

    # ---- MCP 外部工具源 ----
    # 默认关闭：本地开发和 216 个测试不需要额外子进程。
    # 开启后 app 会在 lifespan 里连 MCP server，把它的工具并进 ToolRegistry。
    #
    # mcp_servers 是 JSON 数组（pydantic-settings 会自动 json.loads）：
    #   [{"alias":"hr","args":["scripts/mock_hr_mcp.py"],
    #     "allowlist":["hr.get_leave_balance"]}]
    #
    # 字段说明：
    #   alias      本地短名，决定暴露名 mcp__{alias}__xxx，也进 trace
    #   command    缺省用当前解释器（venv 的 python）
    #   args       启动参数；相对路径基于 cwd
    #   cwd        缺省项目根
    #   env        额外环境变量（会与当前进程环境合并）
    #   allowlist  远端原名列表；为空中则全挂（工具太多会挤占上下文）
    mcp_enabled: bool = False
    mcp_servers: list[dict[str, Any]] = []
    # 单次 MCP 工具调用超时。与 ToolSpec.timeout 对齐，
    # 比内核直接 cancel 更容易拿到服务端的错误上下文。
    mcp_tool_timeout: float = 30.0

    # ---- 数据库后端 ----
    # sqlite（默认）| mysql
    #
    # 为什么默认必须是 sqlite：190 个测试和本地开发不能依赖一个必须起容器的服务。
    # MySQL 只在部署时用，靠 .env 里一个变量切换。
    db_backend: str = "sqlite"

    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "kb"
    mysql_password: str = ""
    mysql_database: str = "kb_agent"
    # 连接池大小。固定 5：够用，而且不会把 MySQL 的 max_connections 吃满。
    mysql_pool_size: int = 5
    # 从池里拿连接的等待上限。没这个上限的话，数据库卡住会让请求永久阻塞。
    mysql_acquire_timeout: float = 3.0

    # ---- 存储 ----
    @property
    def data_dir(self) -> Path:
        return PROJECT_ROOT / "data"

    @property
    def trace_dir(self) -> Path:
        return self.data_dir / "traces"

    @property
    def artifact_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "kb.db"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例。lru_cache 保证 .env 只读一次。

    测试里要换配置时，用 get_settings.cache_clear() 配合 monkeypatch.setenv。
    """
    return Settings()


def reload_settings() -> Settings:
    """强制重读 .env（改完配置不想重启进程时用）。"""
    get_settings.cache_clear()
    return get_settings()
