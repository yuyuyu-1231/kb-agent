"""混合检索（BM25 + 向量）的单测。

三块分开测：
- 分词与 BM25 排序（纯函数）
- 归一化 / 融合（纯函数）
- Retriever 里的接入：开关、去重、排序、doc_name 过滤、无 scroll_all 时降级
"""

from __future__ import annotations

import pytest

from app.services.hybrid import BM25Index, fuse, minmax, tokenize
from app.services.retrieval import Retriever


# --------------------------------------------------------------------------- #
# 分词
# --------------------------------------------------------------------------- #

def test_tokenize_alnum_kept_whole() -> None:
    """P6 / 9.8 / 30% 必须是一个 token——拆开就失去了精确匹配能力。"""
    tokens = tokenize("P6 780 30% 9.8")
    assert "p6" in tokens
    assert "780" in tokens
    assert "30%" in tokens
    assert "9.8" in tokens
    assert "p" not in tokens, "不能拆成 p + 6"


def test_tokenize_chinese_bigram() -> None:
    tokens = tokenize("住宿标准")
    assert "住宿" in tokens
    assert "宿标" in tokens
    assert "标准" in tokens


def test_tokenize_single_char_segment() -> None:
    """整段只有一个字时保留单字，否则一类短查询会零命中。"""
    assert tokenize("税") == ["税"]


def test_tokenize_empty() -> None:
    assert tokenize("") == []


# --------------------------------------------------------------------------- #
# BM25
# --------------------------------------------------------------------------- #

DOCS = [
    "一线城市住宿标准为每人每晚 500 元。",          # 0：手册
    "P6 职级一线城市住宿标准为 780 元/人/晚。",      # 1：表格
    "餐费补贴按每人每天 100 元包干。",               # 2：无关
]


def test_bm25_prefers_rare_exact_token() -> None:
    """P6 只在第 2 篇出现，BM25 必须把它排第一——这正是向量做不到的。"""
    index = BM25Index.build(DOCS)
    ranked = index.top_n("P6 住宿标准是多少", 3)
    assert ranked[0][0] == 1
    assert ranked[0][1] > 0


def test_bm25_respects_allowed_filter() -> None:
    index = BM25Index.build(DOCS)
    ranked = index.top_n("住宿标准", 3, allowed={0, 2})
    assert all(row in (0, 2) for row, _ in ranked)
    assert ranked[0][0] == 0


def test_bm25_no_hit_returns_empty() -> None:
    index = BM25Index.build(DOCS)
    assert index.top_n("八字没一撇的提问", 3) == []


# --------------------------------------------------------------------------- #
# 归一化 / 融合
# --------------------------------------------------------------------------- #

def test_minmax_basic() -> None:
    assert minmax([0.2, 0.6, 0.4]) == pytest.approx([0.0, 1.0, 0.5])


def test_minmax_all_equal() -> None:
    """全相同意味着这一路没有区分度，应该全 0 而不是除零。"""
    assert minmax([0.5, 0.5]) == [0.0, 0.0]


def test_fuse_alpha_extremes() -> None:
    vec = [0.9, 0.1]
    bm = [0.0, 5.0]
    assert fuse(vec, bm, alpha=1.0) == pytest.approx([0.9, 0.1]), "alpha=1 只看向量"
    assert fuse(vec, bm, alpha=0.0) == pytest.approx([0.0, 1.0]), "alpha=0 只看 BM25"


def test_fuse_keeps_cosine_absolute_scale() -> None:
    """余弦的绝对值不能被抹平：0.7 的语义命中要胜过 0.55。"""
    fused = fuse([0.71, 0.55], [0.0, 0.0], alpha=0.5)
    assert fused == pytest.approx([0.355, 0.275])


def test_fuse_bm25_normalized_by_batch_max() -> None:
    """BM25 无上界，必须按本批最大值归一后才能与余弦相加。"""
    fused = fuse([0.5, 0.5], [40.0, 10.0], alpha=0.5)
    assert fused == pytest.approx([0.75, 0.375]), "0.5*40/40=0.5，0.5*10/40=0.125"


def test_fuse_bm25_all_zero() -> None:
    """BM25 全零（查询词没命中）时不能除零，退化为纯向量。"""
    assert fuse([0.6, 0.4], [0.0, 0.0], alpha=0.5) == pytest.approx([0.3, 0.2])


# --------------------------------------------------------------------------- #
# Retriever 接入
# --------------------------------------------------------------------------- #

class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]


class FakeStore:
    """最小可用的假向量库：按固定分数返回，方便断言融合行为。"""

    collection = "fake"
    dim = 2

    def __init__(self, with_scroll: bool = True) -> None:
        self.points = [
            {"text": "一线城市住宿标准 500 元", "doc_id": "手册", "doc_name": "手册",
             "page_no": 5, "section_title": "5.2", "chunk_index": 9},
            {"text": "P6 职级住宿标准 780 元", "doc_id": "对照表", "doc_name": "对照表",
             "page_no": 3, "section_title": "2.1", "chunk_index": 5},
            {"text": "餐费补贴 100 元包干", "doc_id": "手册", "doc_name": "手册",
             "page_no": 5, "section_title": "5.2", "chunk_index": 11},
        ]
        # 向量分：手册最高，表格第二 —— 模拟“语义最近但不是答案”
        self.vec_scores = [0.72, 0.60, 0.30]
        self.calls: list[dict] = []
        if not with_scroll:
            self.scroll_all = None   # type: ignore[assignment]
            return
        self.calls_paged = 0

    async def count(self) -> int:
        return len(self.points)

    async def search(self, vector, *, top_k=5, doc_name=None, score_threshold=None):
        self.calls.append({"top_k": top_k, "doc_name": doc_name})
        out = []
        for p, s in zip(self.points, self.vec_scores):
            if doc_name and p["doc_name"] != doc_name:
                continue
            out.append(dict(p, score=s))
        return out[:top_k]

    async def scroll_all(self, *, limit: int = 1000):
        return [dict(p) for p in self.points]


def _retriever(store: FakeStore, *, hybrid: bool) -> Retriever:
    return Retriever(
        embedder=FakeEmbedder(),
        store=store,   # type: ignore[arg-type]
        hybrid_enabled=hybrid,
        hybrid_alpha=0.5,
        hybrid_candidates=20,
    )


@pytest.mark.asyncio
async def test_hybrid_off_keeps_pure_vector() -> None:
    store = FakeStore()
    hits = await _retriever(store, hybrid=False).search("P6 住宿标准", top_k=3)

    assert [h["doc_id"] for h in hits] == ["手册", "对照表", "手册"]
    assert hits[0]["score"] == 0.72, "纯向量路径的 score 必须保持原样"


@pytest.mark.asyncio
async def test_hybrid_on_promotes_bm25_hit() -> None:
    """P6 只在对照表里出现：BM25 把它顶到第一，融合后应当超过手册。"""
    store = FakeStore()
    hits = await _retriever(store, hybrid=True).search("P6 住宿标准", top_k=3)

    assert hits[0]["doc_id"] == "对照表"
    assert hits[0]["chunk_index"] == 5
    assert hits[0]["score"] > hits[1]["score"], "融合后必须反超语义最近的手册"
    # 两条路的分都留下来了，方便排查“为什么排前面”
    assert hits[0]["bm25_score"] > 0
    assert hits[0]["vec_score"] == pytest.approx(0.60)


@pytest.mark.asyncio
async def test_hybrid_dedups_same_chunk() -> None:
    """两路命中同一条时不能出现两份。"""
    store = FakeStore()
    hits = await _retriever(store, hybrid=True).search("住宿标准", top_k=10)
    keys = [(h["doc_id"], h["chunk_index"]) for h in hits]
    assert len(keys) == len(set(keys))


@pytest.mark.asyncio
async def test_hybrid_sorted_desc_and_bounded() -> None:
    store = FakeStore()
    hits = await _retriever(store, hybrid=True).search("住宿标准", top_k=2)
    assert len(hits) == 2
    scores = [h["score"] for h in hits]
    assert scores == sorted(scores, reverse=True)
    assert all(0.0 <= s <= 1.0 for s in scores), "融合分必须在 0-1"


@pytest.mark.asyncio
async def test_hybrid_respects_doc_name_filter() -> None:
    store = FakeStore()
    hits = await _retriever(store, hybrid=True).search("住宿标准", top_k=5, doc_name="对照表")
    assert [h["doc_id"] for h in hits] == ["对照表"]


@pytest.mark.asyncio
async def test_hybrid_falls_back_without_scroll_all() -> None:
    """假 store / 未来新增实现没有 scroll_all 时，不能把检索打挂。"""
    store = FakeStore(with_scroll=False)
    hits = await _retriever(store, hybrid=True).search("住宿标准", top_k=3)
    assert [h["doc_id"] for h in hits] == ["手册", "对照表", "手册"]


@pytest.mark.asyncio
async def test_bm25_index_rebuilds_when_corpus_changes() -> None:
    store = FakeStore()
    retriever = _retriever(store, hybrid=True)
    await retriever.search("住宿标准", top_k=3)
    first = retriever._bm25_index

    store.points.append({
        "text": "新增文档：值班补贴 50 元", "doc_id": "新", "doc_name": "新",
        "page_no": 1, "section_title": "", "chunk_index": 0,
    })
    store.vec_scores.append(0.1)
    await retriever.search("值班补贴", top_k=3)

    assert retriever._bm25_index is not first, "chunk 数变了必须重建索引"
    assert len(retriever._bm25_docs) == 4


@pytest.mark.asyncio
async def test_stats_reports_hybrid_state() -> None:
    store = FakeStore()
    retriever = _retriever(store, hybrid=True)
    await retriever.search("住宿标准", top_k=3)
    stats = await retriever.stats()
    assert stats["hybrid"]["enabled"] is True
    assert stats["hybrid"]["indexed_chunks"] == 3
