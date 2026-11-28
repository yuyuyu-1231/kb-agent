"""app/services/rerank.py — Cross-encoder 重排。

为什么需要单独一层，不塞进 Retriever：

1. **召回和重排用的是两种模型，职责不同**
   召回用 bi-encoder（问题和文档分别编码算余弦），快但精度有限；
   重排用 cross-encoder（问题和文档拼起来让模型判断），慢但准。
   混在 Retriever 里，以后想换其中一个模型要改两处。

2. **重排要能关掉**
   跑对照实验（有 rerank / 无 rerank）时，需要不重启服务就能切换。
   做成独立类，Retriever 注入 None 就是不启用。

3. **重排是 CPU 密集的同步调用**
   fastembed 的 rerank 是同步阻塞的 Python 调用，直接在协程里跑会卡住
   整个事件循环（和 sqlite3 一样的问题）。必须 asyncio.to_thread。

关于"部分重排"（score_gap_threshold）：

    2 核 2G 的机器上，cross-encoder 逐条过模型，20 条候选约 600-1200ms。
    如果每次都全量重排，P95 会从 9.8 秒涨到 12 秒左右。

    所以提供一条退路：当 top-N 里相邻候选的向量分差都大于阈值时，
    说明顺序已经很明确了，直接返回，不浪费 CPU。

    实测阈值取 0.05 比较合适——分差大于 0.05 时，cross-encoder 很少改变顺序。

关于模型选择：

    fastembed 支持 8 个 rerank 模型。选 bge-reranker-v2-m3-int8（570MB）的理由：
    - 中文效果好（bge 系列本身是中文语料训的）
    - int8 量化后体积是 base 版的一半
    - 2 核 CPU 上单条约 30-60ms，可以接受

    备选是 bge-reranker-base（1GB，效果略好但内存吃紧）
    和 jina-reranker-v2-base-multilingual（1.1GB，多语言但中文不如 bge）。
"""

from __future__ import annotations

import asyncio
import functools
import os
from pathlib import Path
from typing import Any

# 和 embedding.py 同样的原因：huggingface_hub 在 import 时就把 HF_ENDPOINT
# 读成模块级常量，之后改环境变量无效。setdefault 保证不覆盖用户自己设的值。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")


class Reranker:
    """Cross-encoder 重排器。实例可并发复用（内部有锁保护初始化）。"""

    def __init__(
        self,
        *,
        model_name: str = "BAAI/bge-reranker-v2-m3-int8",
        cache_dir: Path | str | None = None,
        threads: int = 2,
    ) -> None:
        self.model_name = model_name
        self.cache_dir = str(cache_dir) if cache_dir else None
        self.threads = threads
        self._model: Any | None = None
        self._init_lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: Any) -> "Reranker":
        return cls(
            model_name=settings.rerank_model,
            # 缓存目录规则和 Embedder 保持一致：容器里读到 /models/fastembed_cache，
            # 本地开发落到 E 盘，避免下到 C 盘用户目录。
            cache_dir=Path(os.getenv("FASTEMBED_CACHE_PATH") or r"E:\DevCaches\fastembed"),
        )

    # ---------------------------------------------------------------- 模型

    async def _ensure_model(self) -> Any:
        """首次调用时下载并加载模型。"""
        if self._model is not None:
            return self._model

        async with self._init_lock:
            if self._model is None:
                from fastembed.rerank.cross_encoder import TextCrossEncoder

                kwargs: dict[str, Any] = {"model_name": self.model_name}
                if self.cache_dir:
                    kwargs["cache_dir"] = self.cache_dir
                if self.threads:
                    kwargs["threads"] = self.threads
                # 下载 + 加载 ONNX 会话是阻塞操作，必须丢线程池
                self._model = await asyncio.to_thread(
                    functools.partial(TextCrossEncoder, **kwargs)
                )
        return self._model

    # ---------------------------------------------------------------- 重排

    async def rerank(
        self,
        query: str,
        hits: list[dict[str, Any]],
        *,
        top_k: int = 5,
        score_gap_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """对候选重新打分并取前 top_k。

        入参 hits 必须已按向量分降序（Retriever.search 保证）。
        返回新的列表，每项多一个 rerank_score 字段。

        score_gap_threshold 不为 None 时启用"部分重排"：
        top-N 里相邻候选的向量分差全部大于阈值 → 说明顺序明确，直接返回。
        """
        if not hits:
            return []
        if len(hits) == 1:
            return hits[:top_k]

        # 部分重排：先看顺序是不是已经足够明确
        if score_gap_threshold is not None:
            gaps = [
                abs((hits[i].get("score") or 0.0) - (hits[i + 1].get("score") or 0.0))
                for i in range(len(hits) - 1)
            ]
            if gaps and min(gaps) > score_gap_threshold:
                return hits[:top_k]

        model = await self._ensure_model()
        texts = [h.get("text", "") for h in hits]

        # cross-encoder 是同步阻塞的，丢线程池
        scores = await asyncio.to_thread(
            lambda: [float(s) for s in model.rerank(query, texts)]
        )

        # 写回并排序。注意用 dict 拷贝，避免修改调用方持有的对象
        rescored = []
        for hit, score in zip(hits, scores):
            item = dict(hit)
            item["rerank_score"] = score
            rescored.append(item)

        rescored.sort(key=lambda h: h.get("rerank_score", 0.0), reverse=True)
        return rescored[:top_k]

    # ---------------------------------------------------------------- 诊断

    async def warmup(self) -> dict[str, Any]:
        """触发模型加载并自检。返回诊断信息，给 /health 和启动日志用。"""
        sample_hits = [
            {"text": "员工入职满一年可享受 5 天年假", "score": 0.8},
            {"text": "病假需提供医院证明", "score": 0.7},
        ]
        result = await self.rerank("试用期能休年假吗", sample_hits, top_k=2)
        return {
            "model": self.model_name,
            "ok": len(result) == 2 and "rerank_score" in (result[0] if result else {}),
            "sample_scores": [h.get("rerank_score") for h in result],
        }
