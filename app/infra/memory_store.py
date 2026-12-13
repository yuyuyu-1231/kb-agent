"""app/infra/memory_store.py — 内存版向量库（不依赖 Docker / Qdrant）。

为什么需要它：

    本机的 Docker Desktop 不稳定——WSL 的 docker-desktop 发行版
    启动几十秒后自己退回 Stopped，Qdrant 起不来。而评测稳定性实验
    （181 条 × N 次）必须能跑，不能卡在基础设施上。

    所以提供一个"进程内向量库"：启动时 parse_pdf 切分 + Embedder 编码，
    检索时用余弦相似度。148 片段这个量级，纯 Python 算余弦也只要几毫秒。

与 QdrantStore 的关系：

    接口刻意对齐（ensure_collection / count / search / get_page_chunks / close
    + collection / dim 两个属性），eval.py 里通过 VECTOR_BACKEND=memory 切换，
    业务代码不用改一行。

    差异只在精度：Qdrant 用 HNSW 近似检索，这里是精确余弦。
    对"稳定性"实验没有影响——稳定性测的是生成波动，不是检索召回精度。

不做的事：

    - 不实现 upsert_chunks / delete_document（评估阶段只读）
    - 不持久化（每次启动重新切分编码，约 1-2 秒）
    - 不支持 doc_name 之外的过滤
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any


def _cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度。未做归一化时也能用，分母加 1e-9 防除零。"""
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    return dot / ((na ** 0.5) * (nb ** 0.5) + 1e-9)


class InMemoryVectorStore:
    """进程内向量库。实例可复用；ensure_collection 幂等。"""

    def __init__(
        self,
        *,
        embedder: Any,
        corpus_dir: Path,
        chunk_size: int,
        overlap: int,
        dim: int = 512,
    ) -> None:
        self.embedder = embedder
        self.corpus_dir = Path(corpus_dir)
        self.chunk_size = chunk_size
        self.overlap = overlap
        # 下面两个属性名要和 QdrantStore 一致（/health 和评估脚本会读）
        self.collection = "kb_chunks"
        self.dim = dim
        self._points: list[dict[str, Any]] = []
        self._ready = False

    @classmethod
    def from_settings(cls, settings: Any, embedder: Any) -> "InMemoryVectorStore":
        return cls(
            embedder=embedder,
            corpus_dir=Path(settings.data_dir) / "corpus",
            chunk_size=settings.chunk_size,
            overlap=settings.chunk_overlap,
            dim=getattr(settings, "embed_dim", 512),
        )

    # ---------------------------------------------------------------- 建库

    async def ensure_collection(self) -> bool:
        """切分 + 编码全部 PDF。幂等：已建过直接返回。"""
        if self._ready:
            return True

        from app.services.ingest import parse_pdf   # 延迟 import，避免循环依赖

        pdfs = sorted(self.corpus_dir.glob("*.pdf"))
        if not pdfs:
            self._ready = True
            return True

        chunks: list[dict[str, Any]] = []
        for pdf in pdfs:
            cs, _parsed = await asyncio.to_thread(
                parse_pdf, pdf, chunk_size=self.chunk_size, overlap=self.overlap
            )
            for c in cs:
                # parse_pdf 不写 doc_id，这里补（和 ingest_corpus.py 的口径一致）
                c["doc_id"] = pdf.stem
                c["doc_name"] = pdf.stem
            chunks.extend(cs)

        vectors = await self.embedder.embed_passages([c.get("text", "") for c in chunks])
        self._points = [dict(c, vector=v) for c, v in zip(chunks, vectors)]
        self._ready = True
        return True

    # ---------------------------------------------------------------- 读

    async def count(self) -> int:
        return len(self._points)

    async def close(self) -> None:
        self._points = []
        self._ready = False

    async def search(
        self,
        vector: list[float],
        *,
        top_k: int = 5,
        doc_name: str | None = None,
        score_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """返回按 score 降序的 chunk 列表，字段名与 QdrantStore.search 一致。"""
        scored: list[tuple[float, dict[str, Any]]] = []
        for p in self._points:
            if doc_name and p.get("doc_name") != doc_name:
                continue
            s = _cosine(vector, p["vector"])
            if score_threshold is not None and s < score_threshold:
                continue
            scored.append((s, p))

        scored.sort(key=lambda x: -x[0])
        return [
            {
                "text": p.get("text", ""),
                "doc_id": p.get("doc_id", ""),
                "doc_name": p.get("doc_name", ""),
                "page_no": p.get("page_no"),
                "section_title": p.get("section_title", ""),
                "chunk_index": p.get("chunk_index"),
                "score": s,
            }
            for s, p in scored[:top_k]
        ]

    async def scroll_all(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        """全量拉 chunk（与 QdrantStore.scroll_all 对齐，去掉向量）。

        limit 只是为了接口对齐（Qdrant 那边是分页大小），内存版一次给全。
        """
        return [{k: v for k, v in p.items() if k != "vector"} for p in self._points]

    async def get_page_chunks(self, doc_id: str, page_no: int) -> list[dict[str, Any]]:
        """取某一页的全部 chunk，按 chunk_index 排序。"""
        out = [
            {k: v for k, v in p.items() if k != "vector"}
            for p in self._points
            if p.get("doc_id") == doc_id and p.get("page_no") == page_no
        ]
        out.sort(key=lambda c: c.get("chunk_index") or 0)
        return out

    # ---------------------------------------------------------------- 诊断

    async def health(self) -> dict[str, Any]:
        return {
            "backend": "memory",
            "collection": self.collection,
            "dim": self.dim,
            "points": len(self._points),
        }
