"""Web 与 MCP Server 必须共用同一个检索器组装入口。"""

from __future__ import annotations

from types import SimpleNamespace

from app.mcp import server


class _FakeEmbedder:
    @classmethod
    def from_settings(cls, settings):
        return object()


class _FakeStore:
    @classmethod
    def from_settings(cls, settings):
        return object()


def test_mcp_server_retriever_respects_hybrid_settings(monkeypatch) -> None:
    """回归：server.build_registry 曾经用默认参构造 Retriever，丢掉混合检索。

    修复后它和 Web 一样走 build_retriever(settings, ...)。这里只验
    “传进去的配置真的落在 Retriever 上”，不加载模型、不连 Qdrant。
    """
    settings = SimpleNamespace(
        rerank_enabled=False,
        rerank_model="unused",
        rerank_candidates=20,
        rerank_gap_threshold=0.0,
        hybrid_enabled=True,
        hybrid_alpha=0.8,
        hybrid_candidates=40,
    )
    captured: dict = {}
    real_build_retriever = server.build_retriever

    def spy(settings_arg, embedder, store):
        retriever, reranker = real_build_retriever(settings_arg, embedder, store)
        captured["retriever"] = retriever
        return retriever, reranker

    monkeypatch.setattr(server, "get_settings", lambda: settings)
    monkeypatch.setattr(server, "Embedder", _FakeEmbedder)
    monkeypatch.setattr(server, "QdrantStore", _FakeStore)
    monkeypatch.setattr(server, "build_ticket_store", lambda settings: object())
    monkeypatch.setattr(server, "build_retriever", spy)

    registry, _ = server.build_registry()

    retriever = captured["retriever"]
    assert retriever.hybrid_enabled is True
    assert retriever.hybrid_alpha == 0.8
    assert retriever.hybrid_candidates == 40
    assert "search_knowledge" in registry
