"""app/services/retrieval.py — 检索封装。

为什么不直接把 embedder + store 暴露给工具层：

1. **query 侧的 instruction 只能在一处加**
   BGE 的用法是 query 加 instruction、passage 不加。如果工具层自己拼前缀，
   迟早有人忘。封在 Retriever 里，调用方永远只传纯查询串。

2. **检索结果的形状要被约束**
   `context.py` 的 `_shrink_retrieval` 假设返回的是「按 score 降序的 JSON 数组」。
   这个契约在 Retriever 的返回值里明确定义，而不是靠"谁调用谁知道"。

3. **页码整页读取需要一个额外的存储访问**
   `read_document_page` 工具要拿某一页的全文，这需要按 doc_id + page_no
   scroll 出该页所有 chunk 再拼接。这个逻辑属于检索层，不属于工具层。

关于 score_threshold：现在默认 None（不过滤）。
实测发现相关命中 0.59-0.76、不相关 0.32-0.52，分界不明显，
所以 v1 先不做阈值拒答，等第 3 周评估数据出来再定。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.infra.embedding import Embedder
from app.infra.qdrant import QdrantStore
from app.services.hybrid import BM25Index, fuse

if TYPE_CHECKING:
    from app.services.rerank import Reranker


class Retriever:
    """检索器。无状态，可并发复用。"""

    def __init__(
        self,
        *,
        embedder: Embedder,
        store: QdrantStore,
        reranker: "Reranker | None" = None,
        rerank_enabled: bool = False,
        rerank_candidates: int = 20,
        rerank_gap_threshold: float | None = None,
        hybrid_enabled: bool = False,
        hybrid_alpha: float = 0.5,
        hybrid_candidates: int = 20,
    ) -> None:
        self.embedder = embedder
        self.store = store
        # 重排相关四个参数全部可缺省：不传就是“纯向量检索”，行为与改造前一致。
        # 这样对照实验只需要改 .env 并重启，不需要改代码。
        self.reranker = reranker
        self.rerank_enabled = rerank_enabled
        self.rerank_candidates = rerank_candidates
        self.rerank_gap_threshold = rerank_gap_threshold

        # ---- 混合检索（BM25 + 向量）----
        # 默认关闭：不传参的旧代码行为完全不变（包括子类 / 测试里手搭的 Retriever）。
        # 主线在 main.py 里按 settings.hybrid_enabled 显式打开。
        self.hybrid_enabled = hybrid_enabled
        self.hybrid_alpha = hybrid_alpha
        self.hybrid_candidates = hybrid_candidates
        self._bm25_index: BM25Index | None = None
        self._bm25_docs: list[dict[str, Any]] = []
        self._bm25_count = -1
        self._bm25_lock = asyncio.Lock()

    @classmethod
    def from_infra(
        cls,
        embedder: Embedder,
        store: QdrantStore,
        reranker: "Reranker | None" = None,
        *,
        rerank_enabled: bool = False,
        rerank_candidates: int = 20,
        rerank_gap_threshold: float | None = None,
        hybrid_enabled: bool = False,
        hybrid_alpha: float = 0.5,
        hybrid_candidates: int = 20,
    ) -> "Retriever":
        return cls(
            embedder=embedder,
            store=store,
            reranker=reranker,
            rerank_enabled=rerank_enabled,
            rerank_candidates=rerank_candidates,
            rerank_gap_threshold=rerank_gap_threshold,
            hybrid_enabled=hybrid_enabled,
            hybrid_alpha=hybrid_alpha,
            hybrid_candidates=hybrid_candidates,
        )

    # ---------------------------------------------------------------- 检索

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        doc_name: str | None = None,
        score_threshold: float | None = None,
        rerank: bool | None = None,
        recall_k: int | None = None,
        hybrid: bool | None = None,
    ) -> list[dict[str, Any]]:
        """语义检索。返回按 score 降序的 chunk 列表。

        降序是给 context.py 的 _shrink_retrieval 用的隐式契约——
        它按「丢低分」的方式裁剪，如果顺序反了会保留最差的内容。

        开了重排时，返回的是按 rerank_score 降序的列表；
        为了不破坏上面的契约，重排后的 score 字段也会同步成 rerank_score。

        rerank / recall_k / hybrid 为 None 时用实例默认值，方便评估脚本单次覆盖。
        """
        if not query or not query.strip():
            return []

        use_rerank = self.rerank_enabled if rerank is None else rerank
        use_hybrid = self.hybrid_enabled if hybrid is None else hybrid
        # 召回数：开了重排就多拿一些候选，否则就是 top_k
        recall = recall_k or (self.rerank_candidates if use_rerank else top_k)
        # 混合检索必须把两路的候选池撑到 hybrid_candidates：
        # 如果两路都只取 top_k（默认 5），并集恒为 10 条，而且“只在 BM25 里出现的
        # 候选没有向量分（记 0）”这个不对称会被放大——实测主集 Recall@5 因此掉 1.3pt。
        if use_hybrid:
            recall = max(recall, self.hybrid_candidates)

        vector = await self.embedder.embed_query(query)

        if use_hybrid:
            hits = await self._hybrid_search(
                query,
                vector,
                top_k=recall,
                doc_name=doc_name,
                score_threshold=score_threshold,
            )
        else:
            hits = await self.store.search(
                vector,
                top_k=recall,
                doc_name=doc_name,
                score_threshold=score_threshold,
            )
        # 防御性排序：即使 store 返回顺序有问题，这里也保证降序
        hits.sort(key=lambda h: h.get("score") or 0.0, reverse=True)

        if use_rerank and self.reranker and len(hits) > 1:
            hits = await self.reranker.rerank(
                query,
                hits,
                top_k=top_k,
                score_gap_threshold=self.rerank_gap_threshold,
            )
            # 重排后把 score 同步成 rerank_score：
            # context.py 的裁剪和前端展示都只认 score，不改这一处会看到“顺序变了但分数没变”。
            for h in hits:
                if "rerank_score" in h:
                    h["score"] = h["rerank_score"]
        else:
            hits = hits[:top_k]

        return hits

    # ---------------------------------------------------------------- 混合检索

    async def _bm25(self) -> tuple[BM25Index, list[dict[str, Any]]]:
        """懒加载 BM25 索引。语料条数变了就重建。

        为什么不放构造时：建索引要全量 scroll 一遍向量库，启动阶段多一个
        网络往返；而且 hybrid 关掉时根本不该花这个钱。

        为什么用 store.count() 判是否重建：上传/删除文档都会改点数。
        当前规模下 count 是一次本地调用，比每次重建便宜得多。
        """
        count = await self.store.count()
        if self._bm25_index is not None and count == self._bm25_count:
            return self._bm25_index, self._bm25_docs

        async with self._bm25_lock:
            if self._bm25_index is None or count != self._bm25_count:
                docs = await self.store.scroll_all()
                self._bm25_index = BM25Index.build([d.get("text", "") for d in docs])
                self._bm25_docs = docs
                self._bm25_count = count
        return self._bm25_index, self._bm25_docs

    async def _hybrid_search(
        self,
        query: str,
        vector: list[float],
        *,
        top_k: int,
        doc_name: str | None,
        score_threshold: float | None,
    ) -> list[dict[str, Any]]:
        """向量 top-N ∪ BM25 top-N，两路归一化后线性加权。

        为什么是“两路各取 top-N 再融合”，不是“在全库上融合”：
        Qdrant 只给 top_k 的分数，拿不到全库分数；而且真拿全库分做
        min-max，两个数量级不同的分布会被拉得非常扭曲。
        取候选并集、在并集内归一化，是工程上常用且可控的做法。

        score_threshold 只作用于向量这一路：融合分是 0-1 的人造分，
        拿余弦阈值去比没有意义，会让整批结果被误杀。
        """
        # 兜底：测试里的假 store / 未来新增的 store 实现可能没有 scroll_all，
        # 这种情况下静默退回纯向量，不把检索打挂。
        if not callable(getattr(self.store, "scroll_all", None)):
            return await self.store.search(
                vector, top_k=top_k, doc_name=doc_name, score_threshold=score_threshold
            )

        index, docs = await self._bm25()
        allowed = None
        if doc_name:
            allowed = {i for i, d in enumerate(docs) if d.get("doc_name") == doc_name}

        vec_hits = await self.store.search(
            vector, top_k=top_k, doc_name=doc_name, score_threshold=score_threshold
        )
        bm_hits = index.top_n(query, top_k, allowed=allowed)

        def key(item: dict[str, Any]) -> tuple:
            # chunk_index 在单份文档内唯一，加上 doc_id 就是全库唯一
            return (item.get("doc_id"), item.get("chunk_index"), item.get("page_no"))

        merged: dict[tuple, dict[str, Any]] = {}
        for h in vec_hits:
            merged[key(h)] = dict(
                h, vec_score=float(h.get("score") or 0.0), bm25_score=0.0
            )
        for row, score in bm_hits:
            d = docs[row]
            item = merged.get(key(d))
            if item is None:
                merged[key(d)] = {
                    "text": d.get("text", ""),
                    "doc_id": d.get("doc_id", ""),
                    "doc_name": d.get("doc_name", ""),
                    "page_no": d.get("page_no"),
                    "section_title": d.get("section_title", ""),
                    "chunk_index": d.get("chunk_index"),
                    "vec_score": 0.0,
                    "bm25_score": float(score),
                }
            else:
                item["bm25_score"] = float(score)

        items = list(merged.values())
        fused = fuse(
            [i["vec_score"] for i in items],
            [i["bm25_score"] for i in items],
            self.hybrid_alpha,
        )
        for item, s in zip(items, fused):
            item["score"] = round(s, 6)
            item["vec_score"] = round(item["vec_score"], 6)
            item["bm25_score"] = round(item["bm25_score"], 6)

        items.sort(key=lambda h: h["score"], reverse=True)
        return items[:top_k]

    # ---------------------------------------------------------------- 整页

    async def get_page(self, doc_id: str, page_no: int) -> dict[str, Any]:
        """取某一页的全文。

        用途：`read_document_page` 工具。当 search_knowledge 返回的 chunk
        被上下文裁剪截断时，模型可以主动"翻到原文那一页"看完整内容——
        这是普通 RAG 做不到的能力，也是本项目的演示亮点之一。

        实现方式是从向量库 scroll 出该页的所有 chunk 再按 chunk_index 拼接，
        而不是重新解析 PDF：省一次磁盘 IO，而且保证与已入库内容完全一致。
        """
        chunks = await self.store.get_page_chunks(doc_id, page_no)

        if not chunks:
            return {
                "found": False,
                "doc_id": doc_id,
                "page_no": page_no,
                "text": "",
                "chunk_count": 0,
            }

        chunks.sort(key=lambda c: c.get("chunk_index") or 0)
        text = "\n".join(c.get("text", "") for c in chunks)

        return {
            "found": True,
            "doc_id": doc_id,
            "doc_name": chunks[0].get("doc_name", ""),
            "page_no": page_no,
            "text": text,
            "chunk_count": len(chunks),
            "sections": sorted({c.get("section_title", "") for c in chunks if c.get("section_title")}),
        }

    # ---------------------------------------------------------------- 诊断

    async def stats(self) -> dict[str, Any]:
        """给 /health 和评估脚本用。"""
        return {
            "collection": self.store.collection,
            "dim": self.store.dim,
            "points": await self.store.count(),
            "hybrid": {
                "enabled": self.hybrid_enabled,
                "alpha": self.hybrid_alpha,
                "indexed_chunks": len(self._bm25_docs),
            },
        }


def build_retriever(
    settings: Any,
    embedder: Embedder,
    store: QdrantStore,
) -> tuple[Retriever, "Reranker | None"]:
    """按 Settings 统一组装检索器——Web（main）与 MCP Server 共用。

    以前两个入口各写一遍组装：main 传了 hybrid / rerank 全部配置，
    MCP Server 只写了 ``Retriever.from_infra(embedder, store)``，
    结果同一个 search_knowledge 在 Web 是 BM25+向量，在 MCP 却是纯向量。
    组装只留这一处，新增检索配置就不会再漏掉某个入口。
    """
    reranker: "Reranker | None" = None
    if settings.rerank_enabled:
        from app.services.rerank import Reranker

        reranker = Reranker.from_settings(settings)

    retriever = Retriever.from_infra(
        embedder,
        store,
        reranker=reranker,
        rerank_enabled=settings.rerank_enabled,
        rerank_candidates=settings.rerank_candidates,
        # 配置里 0.0 表示“不启用部分重排”，转成 None 让 Reranker 走全量路径。
        rerank_gap_threshold=settings.rerank_gap_threshold or None,
        hybrid_enabled=settings.hybrid_enabled,
        hybrid_alpha=settings.hybrid_alpha,
        hybrid_candidates=settings.hybrid_candidates,
    )
    return retriever, reranker
