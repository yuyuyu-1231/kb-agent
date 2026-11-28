"""tests/test_rerank.py — 重排逻辑单测。

为什么不加载真实模型：

    bge-reranker-v2-m3-int8 是 570MB，CI 里下载一次要几分钟，
    而且 Windows / 容器 / GitHub Actions 三处的缓存路径都不一样。
    这里要验的是"排序逻辑"和"部分重排的跳过条件"，
    和模型本身无关——把 _model 换成一个返回固定分数的假对象就够了。

    Reranker.__new__ 会跳过 __init__，所以不会触发模型下载。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.services.rerank import Reranker


def _fake_reranker(scores: list[float]) -> Reranker:
    """造一个已经加载好模型的 Reranker，rerank 返回给定分数。"""
    r = Reranker.__new__(Reranker)
    r.model_name = "fake"
    r.cache_dir = None
    r.threads = 2
    r._model = MagicMock()
    r._model.rerank = lambda q, docs: scores
    return r


# ---------------------------------------------------------------- 正常重排


@pytest.mark.asyncio
async def test_rerank_reorders_by_cross_encoder_score():
    """向量分最高的不一定是最终第一——按 cross-encoder 分数重排。"""
    r = _fake_reranker([0.1, 0.9, 0.5])
    hits = [
        {"text": "A", "score": 0.90},
        {"text": "B", "score": 0.80},
        {"text": "C", "score": 0.70},
    ]
    out = await r.rerank("q", hits, top_k=3)
    assert [h["text"] for h in out] == ["B", "C", "A"]
    assert out[0]["rerank_score"] == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_rerank_truncates_to_top_k():
    r = _fake_reranker([0.5, 0.4, 0.3, 0.2])
    hits = [{"text": c, "score": 0.9 - i * 0.1} for i, c in enumerate("ABCD")]
    out = await r.rerank("q", hits, top_k=2)
    assert len(out) == 2


@pytest.mark.asyncio
async def test_rerank_does_not_mutate_input():
    """返回的是新 dict，不能改到调用方手里的对象。"""
    r = _fake_reranker([0.9, 0.1])
    hits = [{"text": "A", "score": 0.5}, {"text": "B", "score": 0.4}]
    out = await r.rerank("q", hits, top_k=2)
    assert "rerank_score" not in hits[0]
    assert "rerank_score" in out[0]


# ---------------------------------------------------------------- 部分重排


@pytest.mark.asyncio
async def test_rerank_skipped_when_gaps_are_large():
    """相邻分差都大于阈值时跳过重排，不碰模型。"""
    r = _fake_reranker([0.0, 0.0])
    r._model.rerank = MagicMock(side_effect=AssertionError("不该调用模型"))

    hits = [{"text": "A", "score": 0.95}, {"text": "B", "score": 0.40}]
    out = await r.rerank("q", hits, top_k=2, score_gap_threshold=0.05)
    assert [h["text"] for h in out] == ["A", "B"]
    r._model.rerank.assert_not_called()


@pytest.mark.asyncio
async def test_rerank_runs_when_gaps_are_small():
    """分差小于阈值时照常重排。"""
    r = _fake_reranker([0.2, 0.8])
    hits = [{"text": "A", "score": 0.70}, {"text": "B", "score": 0.69}]
    out = await r.rerank("q", hits, top_k=2, score_gap_threshold=0.05)
    assert [h["text"] for h in out] == ["B", "A"]


# ---------------------------------------------------------------- 边界


@pytest.mark.asyncio
async def test_rerank_empty_returns_empty():
    r = _fake_reranker([])
    assert await r.rerank("q", [], top_k=5) == []


@pytest.mark.asyncio
async def test_rerank_single_hit_skips_model():
    r = _fake_reranker([])
    r._model.rerank = MagicMock(side_effect=AssertionError("不该调用模型"))
    out = await r.rerank("q", [{"text": "A", "score": 0.5}], top_k=5)
    assert len(out) == 1
    r._model.rerank.assert_not_called()
