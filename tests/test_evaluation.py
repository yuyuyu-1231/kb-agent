"""app/services/evaluation.py 的聚合口径回归测试。"""

from __future__ import annotations

from app.services.evaluation import ItemResult, aggregate, aggregate_by_batch, aggregate_by_type


def _result(
    item_id: str,
    *,
    refused: bool,
    hit: int,
    total: int = 2,
) -> ItemResult:
    r = ItemResult(
        item_id=item_id,
        item_type="direct",
        answerable="full",
        expected_action="answer",
        question="q",
    )
    r.refused = refused
    r.keypoints_hit = hit
    r.keypoints_total = total
    return r


def test_keypoint_coverage_same_denominator_in_summary_and_groups() -> None:
    """总体与分组必须用同一口径：只统计未拒答的可答题。

    回归背景：之前 aggregate() 用 answered_items 作分母（1.0），
    _aggregate_groups() 却用全部 answerable（0.5），
    导致报告里同一个“关键点覆盖”出现两个对不上的数。
    """
    results = [
        _result("answered", refused=False, hit=2),
        _result("refused", refused=True, hit=0),
    ]

    summary = aggregate(results)

    assert summary["L2_keypoint_coverage"] == 1.0
    assert aggregate_by_type(results)["direct"]["keypoint_coverage"] == 1.0
    assert aggregate_by_batch(results)["unknown"]["keypoint_coverage"] == 1.0
