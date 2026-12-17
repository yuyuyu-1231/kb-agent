"""scripts/rescore.py 的回归测试：离线重算不能丢 L4 字段。"""

from __future__ import annotations

from app.services.evaluation import aggregate
from scripts import rescore


def test_rebuild_preserves_l4_attribution_and_context_fields() -> None:
    """rebuild 漏了 llm_ms / tool_ms / ttft_ms / max_context_tokens 会清零。

    回归背景：2026-12-13 的 rescored 报告里 L4_llm_ms_total 从 365225
    变成 0、L4_context_samples 从 100 变成 0。字段都在原始报告里，
    只是 rebuild 没拷进 ItemResult。
    """
    raw = {
        "id": "D01",
        "type": "direct",
        "answerable": "full",
        "expected_action": "answer",
        "question": "年假有几天？",
        "answer": "年假 5 天。[1]",
        "retrieved_chunks": [0],
        "recall_hit": True,
        "reciprocal_rank": 1.0,
        "cited_pages": [1],
        "expected_pages": [1],
        "citation_ok": True,
        "keypoints_hit": 1,
        "keypoints_total": 1,
        "must_not_hits": [],
        "stop_reason": "answered",
        "steps": 2,
        "tool_sequence": ["search_knowledge"],
        "action_correct": True,
        "ticket_id": None,
        "latency_ms": 5000,
        "llm_ms": 4800,
        "tool_ms": 100,
        "ttft_ms": 350,
        "tokens": 1234,
        "max_context_tokens": 2222,
        "error": "",
    }

    rebuilt = rescore.rebuild(raw, {})
    summary = aggregate([rebuilt])

    assert rebuilt.llm_ms == 4800
    assert rebuilt.tool_ms == 100
    assert rebuilt.ttft_ms == 350
    assert rebuilt.max_context_tokens == 2222
    assert summary["L4_llm_ms_total"] == 4800
    assert summary["L4_tool_ms_total"] == 100
    assert summary["L4_llm_ratio"] == 0.96
    assert summary["L4_ttft_p50_ms"] == 350.0
    assert summary["L4_context_p50"] == 2222.0
    assert summary["L4_context_samples"] == 1
