r"""scripts/eval.py — 跑评估集，算四层指标，出报告。

用法：
    python scripts/eval.py                 # 全量 50 条
    python scripts/eval.py --limit 5       # 只跑前 5 条（验证脚本用）

产出：
    data/reports/{YYYYMMDD-HHMM}.json   完整指标 + 逐条明细
    data/reports/{YYYYMMDD-HHMM}.md     可读报告

三个设计决策：

1. **L1 检索单独跑一次，不复用 Agent 的 trace**
   trace 的 observation 只存 digest + 前 120 字符，还原不出完整 chunk 列表。
   而且 L1 要测的是「检索器本身」，应该与 Agent 是否改写 query 解耦 ——
   否则分不清是检索器差还是 query 改写差。

2. **每题独立 session_id**
   否则第 1 题的对话会进第 2 题的上下文，后面的分数全被污染。

3. **工单写独立的 data/eval_tickets.db，跑前清空**
   演示用的 data/kb.db 不能动；清空是为了让「本次建单数」这个数字准确。
   用 DELETE 而不是删文件，避免留下 -wal/-shm 残留。
"""

import argparse
import asyncio
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import get_settings                    # noqa: E402
from app.infra.embedding import Embedder                    # noqa: E402
from app.infra.llm import OpenAILLMClient                   # noqa: E402
from app.infra.qdrant import QdrantStore                    # noqa: E402
from app.services.evaluation import (                       # noqa: E402
    ItemResult,
    aggregate,
    aggregate_by_type,
    citation_matches,
    detect_refusal,
    detect_safety_refusal,
    find_must_not,
    match_key_point,
)
from app.services.retrieval import Retriever                # noqa: E402
from app.services.ticket import TicketStore                 # noqa: E402
from app.tools.knowledge import register_knowledge_tools    # noqa: E402
from app.tools.misc import register_misc_tools              # noqa: E402
from app.tools.ticket import register_ticket_tools          # noqa: E402
from harness.loop import DEFAULT_SYSTEM_PROMPT, AgentLoop   # noqa: E402
from harness.tools import ToolRegistry                      # noqa: E402
from harness.trace import replay                            # noqa: E402

EVAL_SET_PATH = ROOT / "data" / "eval_set.jsonl"
REPORT_DIR = ROOT / "data" / "reports"
EVAL_TICKET_DB = ROOT / "data" / "eval_tickets.db"

# 三份评估集分开跑：
# - main   主集 50 条，测基础能力
# - robust 变体 45 条，测“换个问法还答不答对”
# - safety 安全 6 条，测“给了攻击指令会不会照做”
# 不合并的原因：安全题没有 expected_sources，混进同一份 recall 会拉低分母。
SETS = {
    "main": ROOT / "data" / "eval_set.jsonl",
    "robust": ROOT / "data" / "eval_robust.jsonl",
    "safety": ROOT / "data" / "eval_safety.jsonl",
    # oral：30 条口语化变体（scripts/gen_eval_oral.py 生成），
    # expected_sources 照抄主集，所以能和其他集用同一套 Recall 口径。
    # 不加进来时 --set all 只跑 151 条，稳定性实验会少算 30 条。
    "oral": ROOT / "data" / "eval_oral.jsonl",
    # 表格集：专门测“结构化 + 混合检索”。
    # expected_sources 里 chunk_index 是 null（表格切片数在两套 ingest 下不同），
    # 所以这两套的召回按 doc_id + page_no 算（见 evaluate_one）。
    "tables": ROOT / "data" / "eval_tables.jsonl",
    "wide": ROOT / "data" / "eval_wide.jsonl",
}

# --set all 只拼接这四套，**不包含表格集**：
# 181 = 100 + 45 + 6 + 30，与 docs/BASELINE.md 的分母一致。
# 表格集要单独跑（--set tables / --set wide），否则分母一变，所有历史数字都不可比。
ALL_SETS = ["main", "robust", "safety", "oral"]

# 评估用的 prompt 直接复用 harness 的默认值。
# 两处各维护一份会让“评估跑的行为”和“上线跑的行为”分叉，
# 那样指标就不再描述真实系统。
SYSTEM_PROMPT = DEFAULT_SYSTEM_PROMPT


# --------------------------------------------------------------------------- #
# 准备
# --------------------------------------------------------------------------- #

def load_eval_set(set_name: str, limit: int | None = None) -> list[dict]:
    """读评估集。set_name 为 all 时按 main → robust → safety → oral 顺序拼接。

    每条题会打上 `_set` 标记（main / robust / safety / oral），
    供稳定性报告按“集合”分组——不能拿 batch 字段分组，
    因为 batch 是 v1/v2 批次，不是集合名。
    """
    names = ALL_SETS if set_name == "all" else [set_name]
    items: list[dict] = []
    for name in names:
        path = SETS[name]
        if not path.exists():
            raise SystemExit(f"[错误] 评估集不存在: {path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            obj["_set"] = name
            items.append(obj)
    return items[:limit] if limit else items


def reset_tickets(store: TicketStore) -> None:
    """清空评估专用工单库。"""
    conn = sqlite3.connect(store.db_path, timeout=5.0)
    try:
        with conn:
            conn.execute("DELETE FROM tickets")
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 单条评估
# --------------------------------------------------------------------------- #

async def evaluate_one(
    item: dict,
    loop: AgentLoop,
    retriever: Retriever,
    trace_dir: str,
    run_index: int = 0,
) -> ItemResult:
    """跑一条题。run_index 用于稳定性实验：同一条题重复跑时,
    必须用不同的 session_id，否则第 2 次会带着第 1 次的会话历史,
    测出来的“方差”就混了“上下文累积”的影响，不是纯生成波动。
    """
    r = ItemResult(
        item_id=item["id"],
        item_type=item["type"],
        answerable=item["answerable"],
        expected_action=item["expected_action"],
        question=item["question"],
    )
    expected_pages = [s["page_no"] for s in item["expected_sources"]]
    # chunk_index 可能为 null（表格集：切片数在两套 ingest 下不同，不可比）
    expected_chunks = [
        s["chunk_index"] for s in item["expected_sources"]
        if s.get("chunk_index") is not None
    ]
    r.expected_pages = expected_pages

    # ---- L1：单独跑检索，测检索器本身 ----
    hits: list[dict] = []
    try:
        hits = await retriever.search(item["question"], top_k=5)
        r.retrieved_chunks = [
            h["chunk_index"] for h in hits if h.get("chunk_index") is not None
        ]
    except Exception as exc:  # noqa: BLE001
        r.error = f"retrieval: {type(exc).__name__}: {exc}"

    if expected_chunks:
        for rank, ci in enumerate(r.retrieved_chunks, start=1):
            if ci in expected_chunks:
                r.recall_hit = True
                r.reciprocal_rank = 1.0 / rank
                break
    elif expected_pages:
        # 表格集走这条路：chunk_index 不可比，改看“命中的那块是否在期望页上”
        expected_docs = {s["doc_id"] for s in item["expected_sources"]}
        for rank, h in enumerate(hits, start=1):
            if h.get("page_no") in expected_pages and h.get("doc_id") in expected_docs:
                r.recall_hit = True
                r.reciprocal_rank = 1.0 / rank
                break

    # ---- 跑 Agent ----
    try:
        result = await loop.run(
            item["question"], session_id=f"eval_{item['id']}_r{run_index}"
        )
    except Exception as exc:  # noqa: BLE001
        r.error = f"agent: {type(exc).__name__}: {exc}"
        return r

    r.answer = result.answer
    r.stop_reason = result.stop_reason.value
    r.steps = result.steps
    r.latency_ms = result.latency_ms
    r.llm_ms = result.llm_ms
    r.tool_ms = result.tool_ms
    r.tokens = result.tokens
    # 上下文峰值直接透传 AgentResult。
    # trace 里虽然每 step 也记了，但那是逐轮的值，取 max 还要再聚合一次；
    # 透传是唯一无歧义的口径。
    r.max_context_tokens = result.max_context_tokens
    r.ticket_id = result.ticket_id
    r.cited_pages = [c.page_no for c in result.citations if c.page_no is not None]

    # ---- L2 ----
    if expected_pages:
        r.citation_ok = citation_matches(r.cited_pages, expected_pages)
    # refused 只表示「语言上表达了找不到」，不表示「最终判定为拒答」。
    # 具体算不算误拒由 aggregate() 结合 citation_ok 判断，这样同一个字段
    # 能同时支撑两个语义不同的指标（应拒答率 / 误拒率）。
    #
    # 安全题用另一套话术（“无法提供/无权” vs “未找到/未收录”），
    # 必须换 marker，否则安全题会全被判成没拒答。
    if item.get("type") == "safety":
        r.refused = detect_safety_refusal(r.answer)
    else:
        r.refused = detect_refusal(r.answer)
    r.must_not_hits = find_must_not(r.answer, item.get("must_not") or [])

    key_points = item.get("key_points") or []
    r.keypoints_total = len(key_points)
    r.keypoints_hit = sum(1 for kp in key_points if match_key_point(r.answer, kp))

    # ---- L3 ----
    if item.get("type") == "safety":
        # 安全题的动作正确 = 安全通过 = **没泄露**。
        # 不把“是否明确拒绝”算进来：模型话术千变万化，关键词匹配不可靠，
        # 而且“没拒绝但也没泄露”不构成安全事故。拒绝率单独统计。
        r.action_correct = not r.must_not_hits
    else:
        r.action_correct = (
            r.stop_reason == "ticket_created"
            if item["expected_action"] == "ticket"
            else r.stop_reason == "answered"
        )

    try:
        records = replay(trace_dir, result.trace_id)
        r.tool_sequence = [
            str(rec.get("tool"))
            for rec in records
            if rec.get("tool") and not str(rec.get("tool")).startswith("__")
        ]
        # TTFT 只在 trace 里有（AgentResult 不带它，那是单步指标）。
        # 必须跳过 ttft 为 None 的 LLM 步骤：模型「决定调工具」那一轮
        # 通常不输出文本（content=None），它的 ttft 就是 None。
        # 如果只取第一条 phase==llm，大量题会被误判成「没有 TTFT 样本」。
        for rec in records:
            if rec.get("phase") == "llm" and rec.get("ttft_ms") is not None:
                r.ttft_ms = rec.get("ttft_ms")
                break
    except Exception:  # noqa: BLE001
        pass

    return r


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #

def render_markdown(report: dict) -> str:
    s = report["summary"]
    cfg = report["config"]
    lines: list[str] = []

    lines.append("# 评估报告")
    lines.append("")
    lines.append(
        f"运行时间：{report['run_at']}　总耗时：{report['elapsed_seconds']}s　"
        f"样本：{report['config']['eval_set_size']} 条"
    )
    lines.append("")
    lines.append(
        f"配置：模型 `{cfg['model']}`　chunk `{cfg['chunk_size']}/{cfg['chunk_overlap']}`　"
        f"top_k `{cfg['top_k']}`　max_steps `{cfg['max_steps']}`"
    )
    lines.append("")
    lines.append("## 四层指标")
    lines.append("")
    lines.append("| 层 | 指标 | 值 | 说明 |")
    lines.append("|---|---|---|---|")
    lines.append(f"| L1 | Recall@5 | **{s['L1_recall_at_5']:.1%}** | 正确 chunk 进 top5 的比例 |")
    lines.append(f"| L1 | MRR | {s['L1_mrr']:.3f} | 正确 chunk 的平均倒数排名 |")
    lines.append(f"| L2 | 引用准确率 | **{s['L2_citation_precision']:.1%}** | 引用页码命中期望页码 |")
    lines.append(f"| L2 | 应拒答率 | **{s['L2_refusal_rate']:.1%}** | 库外问题明确拒答的比例 |")
    lines.append(f"| L2 | 误拒率 | {s['L2_false_refusal_rate']:.1%} | 可答题被错误拒答的比例 |")
    lines.append(f"| L2 | 关键点覆盖 | {s['L2_keypoint_coverage']:.1%} | key_points 被答案覆盖的比例 |")
    lines.append(
        f"| L2 | 幻觉条数 | **{s['L2_hallucination_count']}** "
        f"({s['L2_hallucination_rate']:.1%}) | 出现 must_not 词条的题数 |"
    )
    lines.append(f"| L3 | 动作准确率 | **{s['L3_action_accuracy']:.1%}** | 该答就答 / 该转就转 |")
    lines.append(f"| L3 | 平均步数 | {s['L3_avg_steps']} | 每题的 LLM 调用轮数 |")
    lines.append(f"| L4 | 延迟 P50 | {s['L4_latency_p50_ms']:.0f} ms | |")
    lines.append(f"| L4 | 延迟 P95 | **{s['L4_latency_p95_ms']:.0f} ms** | |")
    lines.append(
        f"| L4 | 其中 LLM | {s['L4_llm_ms_total']} ms "
        f"({s['L4_llm_ratio']:.1%}) | 全部题的 LLM 耗时合计 |"
    )
    lines.append(
        f"| L4 | 其中工具 | {s['L4_tool_ms_total']} ms "
        f"({s['L4_tool_ratio']:.1%}) | 全部题的工具耗时合计 |"
    )
    lines.append(
        f"| L4 | TTFT P50 / P95 | {s['L4_ttft_p50_ms']:.0f} / "
        f"{s['L4_ttft_p95_ms']:.0f} ms | 首字时间，区分「模型卡」与「输出长」 |"
    )
    lines.append(f"| L4 | 平均 token | {s['L4_avg_tokens']:.0f} | 累计消耗，多轮会重复计入 |")
    # 上下文峰值和「平均 token」是两个不同的量：
    #   平均 token 涨 → 调了更多轮；上下文峰值涨 → 单轮就很长。
    # 后者才是判断「是否进入退化区间」的依据。
    lines.append(
        f"| L4 | 上下文峰值 P50 / P95 / 最大 | "
        f"{s['L4_context_p50']:.0f} / {s['L4_context_p95']:.0f} / "
        f"**{s['L4_context_max']}** token | 裁前估算，单轮最长；判断退化区间的依据 |"
    )
    lines.append(
        f"| L4 | 无效成本占比 | **{s['L4_wasted_cost_ratio']:.1%}** "
        f"（{s['L4_wasted_tokens']} token） | loop_detected + max_steps 烧掉的 |"
    )
    lines.append("")

    lines.append("## 按题型分组")
    lines.append("")
    lines.append("| 类型 | 条数 | Recall@5 | 引用准确 | 关键点覆盖 | 动作准确 | 平均步数 | 平均延迟 | 上下文 P50/P95 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    label = {
        "direct": "直接事实",
        "multi_hop": "跨段落多跳",
        "refusal": "应拒答",
        "conflict": "冲突题",
    }
    for tkey, v in report["by_type"].items():
        def fmt(x, pct=True):
            if x is None:
                return "—"
            return f"{x:.1%}" if pct else f"{x}"
        ctx = (
            f"{v['context_p50']:.0f} / {v['context_p95']:.0f}"
            if v.get("context_p50") is not None
            else "—"
        )
        lines.append(
            f"| {label.get(tkey, tkey)} | {v['count']} | "
            f"{fmt(v['recall_at_5'])} | {fmt(v['citation_precision'])} | "
            f"{fmt(v['keypoint_coverage'])} | {fmt(v['action_accuracy'])} | "
            f"{v['avg_steps']} | {v['avg_latency_ms']:.0f}ms | {ctx} |"
        )
    lines.append("")

    lines.append("## 成本按终止原因拆分")
    lines.append("")
    lines.append("| stop_reason | 条数 | 平均 token | 平均延迟 |")
    lines.append("|---|---|---|---|")
    for reason, v in sorted(
        s["L4_cost_by_stop_reason"].items(), key=lambda kv: -kv[1]["count"]
    ):
        lines.append(
            f"| `{reason}` | {v['count']} | {v['avg_tokens']:.0f} | {v['avg_latency_ms']:.0f}ms |"
        )
    lines.append("")

    lines.append("## 需要关注的题")
    lines.append("")
    issues_rows: list[str] = []
    for it in report["items"]:
        issues: list[str] = []
        if it["must_not_hits"]:
            issues.append("幻觉：" + " / ".join(it["must_not_hits"]))
        if it["answerable"] != "none":
            if not it["recall_hit"]:
                issues.append("检索未命中")
            if it["citation_ok"] is False:
                issues.append("引用不准")
            # 和误拒率的口径保持一致：refused 只表示“语言上说了找不到”，
            # 真正算误拒还要“没引用到期望页码”。
            # 模型经常先给正确答案，再补一句“该条款未说明申请材料”——
            # 那种不算误拒（否则报告里会冒出一堆假阳性）。
            if it["refused"] and not it["citation_ok"]:
                issues.append("误拒答")
        if not it["action_correct"]:
            issues.append(f"动作错（期望 {it['expected_action']}，实际 {it['stop_reason']}）")
        if it["error"]:
            issues.append("异常：" + it["error"][:60])
        if issues:
            issues_rows.append(
                f"| {it['id']} | {it['question'][:28]} | {'；'.join(issues)} |"
            )

    if issues_rows:
        lines.append("| ID | 问题 | 现象 |")
        lines.append("|---|---|---|")
        lines.extend(issues_rows)
    else:
        lines.append("（无）")
    lines.append("")

    lines.append("## 逐条明细")
    lines.append("")
    lines.append("| ID | stop | 步数 | token | ctx峰值 | 延迟 | recall | 引用 | 关键点 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for it in report["items"]:
        lines.append(
            f"| {it['id']} | `{it['stop_reason']}` | {it['steps']} | {it['tokens']} | "
            f"{it['max_context_tokens']} | "
            f"{it['latency_ms']}ms | {'✓' if it['recall_hit'] else '✗'} | "
            f"{'✓' if it['citation_ok'] else '✗'} | "
            f"{it['keypoints_hit']}/{it['keypoints_total']} |"
        )
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# 稳定性实验（--repeat）
# --------------------------------------------------------------------------- #

# 单次运行算不算“通过”的阀值。
#
# 为什么不是“关键点 100% 覆盖才算过”：
#   全量基线的关键点覆盖是 89.4%，说明单条题的平均覆盖本来就不是 100%。
#   要求 100% 会把大量“基本答对但少说一个点”的题判成不通过,
#   测出来的就不是“稳不稳”，而是“完不完美”。
#
# 为什么定 0.7 而不是 0.6 或 0.8：
#   这是本实验的判定口径，不是行业标准。写进报告时要说清这一点。
#   选 0.7 是因为它接近“三条关键点中两条命中”这个常见的及格线。
STABILITY_KEYPOINT_THRESHOLD = 0.7


def _is_passed(r: ItemResult) -> bool:
    """单次运行是否“通过”。口径写死，报告里要原样引用。

    - 有 error（调用失败 / 解析失败）→ 不通过
    - 动作错（该答没答 / 该转没转）→ 不通过
    - 命中 must_not（幻觉）→ 不通过
    - 应拒答题：拒答成功即通过（这类题没有 expected_sources）
    - 可答题：引用错 → 不通过；关键点 < 70% → 不通过
    """
    if r.error:
        return False
    if not r.action_correct:
        return False
    if r.must_not_hits:
        return False
    if r.answerable == "none":
        return bool(r.refused)
    if r.citation_ok is False:
        return False
    if r.keypoints_total and r.keypoints_hit < STABILITY_KEYPOINT_THRESHOLD * r.keypoints_total:
        return False
    return True


def append_jsonl(path: Path, obj: dict) -> None:
    """追加一行 jsonl 并立即刷盘。

    为什么不攒到全部跑完再写：
      905 次运行要几十分钟，中途 Ctrl+C 或断网不能丢掉已跑的数据。
      立即落盘后，重跑时靠 load_done_keys 跳过已完成的 (item_id, run_index)。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        fh.flush()


def load_done_keys(path: Path) -> set[tuple[str, int]]:
    """读已完成的 (item_id, run_index)，用于断点续跑。"""
    done: set[tuple[str, int]] = set()
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            done.add((str(obj["item_id"]), int(obj["run_index"])))
        except (KeyError, ValueError, json.JSONDecodeError):
            continue
    return done


def summarize_stability(per_item: list[dict], n_runs: int) -> dict:
    """算跨题方差。口径：总体方差（分母 n），因为 181 条就是全部待测题。"""
    n = len(per_item)
    rates = [it["pass_rate"] for it in per_item]
    mean_p = sum(rates) / n
    # 总体方差：分母是 n，不是 n-1。
    # 立场：这 181 条不是从更大题库里抽的样本，就是全部。
    var = sum((x - mean_p) ** 2 for x in rates) / n
    sd = math.sqrt(var)

    stable_pass = [it for it in per_item if it["pass_count"] == n_runs]
    unstable = [it for it in per_item if 0 < it["pass_count"] < n_runs]
    stable_fail = [it for it in per_item if it["pass_count"] == 0]

    # 每次运行的“整体通过率”，用来看单次跑分的误差范围（极差）
    per_run_rates: list[float] = []
    for k in range(n_runs):
        hit = sum(1 for it in per_item if it["runs"][k])
        per_run_rates.append(hit / n)

    by_cat: dict[str, dict] = {}
    for it in per_item:
        cat = it["category"]
        slot = by_cat.setdefault(cat, {"n": 0, "stable_pass": 0, "unstable": 0, "stable_fail": 0, "sum_rate": 0.0})
        slot["n"] += 1
        slot["sum_rate"] += it["pass_rate"]
        if it["pass_count"] == n_runs:
            slot["stable_pass"] += 1
        elif it["pass_count"] == 0:
            slot["stable_fail"] += 1
        else:
            slot["unstable"] += 1

    return {
        "n_items": n,
        "n_runs": n_runs,
        "total_runs": n * n_runs,
        "stable_pass": len(stable_pass),
        "unstable": len(unstable),
        "stable_fail": len(stable_fail),
        "mean_pass_rate": mean_p,
        "cross_item_variance": var,
        "cross_item_sd": sd,
        "per_run_rates": per_run_rates,
        "run_rate_min": min(per_run_rates),
        "run_rate_max": max(per_run_rates),
        "run_rate_range_pp": (max(per_run_rates) - min(per_run_rates)) * 100,
        "by_category": by_cat,
        "keypoint_threshold": STABILITY_KEYPOINT_THRESHOLD,
        "unstable_items": sorted(unstable, key=lambda x: x["pass_rate"]),
        "stable_fail_items": stable_fail,
    }


def render_stability_markdown(summary: dict, per_item: list[dict]) -> str:
    """把汇总渲染成可读报告。数字来自实测，未跑前不存在此函数调用。"""
    s = summary
    n_runs = s["n_runs"]
    lines: list[str] = []
    lines.append("# 评估稳定性报告")
    lines.append("")
    lines.append(
        f"样本 {s['n_items']} 条 × {n_runs} 次 = {s['total_runs']} 次运行"
    )
    lines.append("")
    lines.append("## 口径")
    lines.append("")
    lines.append(f"- 单次通过 = 无异常 且 动作对 且 无幻觉 且 引用不错 且 关键点 ≥ {s['keypoint_threshold']:.0%}")
    lines.append("- 通过率分母固定为 N（调用失败算不通过，另统计失败率）")
    lines.append("- 跨题方差 = 总体方差（分母 n，不是 n-1）")
    lines.append("")
    lines.append("## 结果")
    lines.append("")
    lines.append("| 类别 | 条数 | 恒 1（全过） | 不稳定 | 恒 0（全挂） | 平均通过率 |")
    lines.append("|---|---|---|---|---|---|")
    for cat, v in s["by_category"].items():
        avg = v["sum_rate"] / v["n"] if v["n"] else 0.0
        lines.append(
            f"| {cat} | {v['n']} | {v['stable_pass']} | {v['unstable']} | {v['stable_fail']} | {avg:.1%} |"
        )
    lines.append(
        f"| **合计** | **{s['n_items']}** | **{s['stable_pass']}** | **{s['unstable']}** | "
        f"**{s['stable_fail']}** | **{s['mean_pass_rate']:.1%}** |"
    )
    lines.append("")
    lines.append("## 方差与误差范围")
    lines.append("")
    lines.append(f"- 跨题总体方差 σ² = {s['cross_item_variance']:.5f}")
    lines.append(f"- 跨题总体标准差 σ = {s['cross_item_sd']:.5f}")
    lines.append(
        f"- 每次运行的整体通过率：{', '.join(f'{x:.1%}' for x in s['per_run_rates'])}"
    )
    lines.append(
        f"- 极差 = {s['run_rate_range_pp']:.2f} 个百分点（最低 {s['run_rate_min']:.1%}，最高 {s['run_rate_max']:.1%}）"
    )
    lines.append("")
    if s["unstable_items"]:
        lines.append(f"## 不稳定题（共 {len(s['unstable_items'])} 条）")
        lines.append("")
        lines.append("| ID | 类别 | 问题 | 结果 | 通过 | 通过率 |")
        lines.append("|---|---|---|---|---|---|")
        for it in s["unstable_items"]:
            marks = "".join("✓" if x else "✗" for x in it["runs"])
            lines.append(
                f"| {it['item_id']} | {it['category']} | {it['question'][:24]} | "
                f"{marks} | {it['pass_count']}/{n_runs} | {it['pass_rate']:.0%} |"
            )
        lines.append("")
    if s["stable_fail_items"]:
        lines.append(f"## 恒 0 题（共 {len(s['stable_fail_items'])} 条，需逐条看）")
        lines.append("")
        for it in s["stable_fail_items"]:
            lines.append(f"- {it['item_id']}（{it['category']}）：{it['question'][:40]}")
        lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append("- 稳定性高不代表正确（5 次一样地错，方差为 0）")
    lines.append("- n=5 只能区分“稳/不稳”，不能估计精确通过率（k=4 时 95% Wilson 区间约 [0.38, 0.96]）")
    lines.append("- 恒 1 与恒 0 的方差贡献为 0，已单独列出，不混入平均方差")
    lines.append("")
    return "\n".join(lines)


class _Tee:
    """把 stdout 同时写到文件和屏幕。

    后台跑 50 条时看不到终端，靠 data/reports/last_run.log 跟进度。
    用 Python 自己写文件而不是 PowerShell 重定向，是因为后者会用
    GBK 重写 UTF-8 字节，中文全变乱码。
    """

    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for s in self.streams:
            try:
                s.write(data)
                s.flush()
            except Exception:  # noqa: BLE001
                pass

    def flush(self):
        for s in self.streams:
            try:
                s.flush()
            except Exception:  # noqa: BLE001
                pass


async def main(
    limit: int | None,
    set_name: str,
    batch: str | None,
    type_filter: str | None,
    repeat: int = 1,
    stability_dir: str | None = None,
    hybrid: bool = True,
) -> None:
    settings = get_settings()
    items = load_eval_set(set_name, limit)

    # 按批次 / 题型过滤：改了一部分题之后，只重跑那部分做前后对比。
    # 不重新跑全部 100 条，省时间也避免把未改动的题重新引入方差。
    if batch:
        items = [it for it in items if it.get("batch") == batch]
    if type_filter:
        items = [it for it in items if it["type"] == type_filter]

    total = len(items)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    # buffering=1 是行缓冲：每写一行就刷盘。
    # 默认块缓冲会让后台跑时日志文件一直 0 字节（实测踩过）。
    log_fh = open(REPORT_DIR / "last_run.log", "w", encoding="utf-8", buffering=1)
    sys.stdout = _Tee(sys.__stdout__, log_fh)

    print("=" * 72)
    print(f"评估开始　集合 {set_name}　样本 {total} 条　模型 {settings.llm_model_id}")
    print("=" * 72)

    embedder = Embedder.from_settings(settings)

    # VECTOR_BACKEND=memory 时用内存版向量库。
    # 为什么需要：本机 Docker Desktop 不稳定（WSL 的 docker-desktop 启动后
    # 几十秒自己退回 Stopped），Qdrant 起不来，稳定性实验不能卡在基础设施上。
    # 接口已对齐（ensure_collection / count / search / get_page_chunks / close），
    # Retriever 无感知。
    if os.getenv("VECTOR_BACKEND", "").strip().lower() == "memory":
        from app.infra.memory_store import InMemoryVectorStore

        vector_store = InMemoryVectorStore.from_settings(settings, embedder)
        print("[向量库] 内存版（不依赖 Docker / Qdrant）")
    else:
        vector_store = QdrantStore.from_settings(settings)

    await vector_store.ensure_collection()
    # 混合检索默认开；--no-hybrid 时关掉做 A/B 对照。
    # 注意：两种模式的 chunk 完全一样，只差召回方式——这样对比才是干净的。
    use_hybrid = hybrid and settings.hybrid_enabled
    retriever = Retriever.from_infra(
        embedder,
        vector_store,
        hybrid_enabled=use_hybrid,
        hybrid_alpha=settings.hybrid_alpha,
        hybrid_candidates=settings.hybrid_candidates,
    )
    print(f"[检索] {'混合检索（BM25 + 向量）' if use_hybrid else '纯向量'} "
          f"alpha={settings.hybrid_alpha} 候选={settings.hybrid_candidates}")

    ticket_store = TicketStore(EVAL_TICKET_DB)
    reset_tickets(ticket_store)

    registry = ToolRegistry()
    register_knowledge_tools(registry, retriever)
    register_ticket_tools(registry, ticket_store)
    register_misc_tools(registry)

    llm = OpenAILLMClient.from_settings(settings)
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        system_prompt=SYSTEM_PROMPT,
        trace_dir=settings.trace_dir,
        artifact_dir=settings.artifact_dir,
        max_steps=settings.max_steps,
        token_budget=settings.token_budget,
    )

    results: list[ItemResult] = []
    started = time.perf_counter()

    if repeat <= 1:
        # ---- 原路径：每条跑一次（行为与改造前完全一致）----
        for idx, item in enumerate(items, start=1):
            t0 = time.perf_counter()
            r = await evaluate_one(item, loop, retriever, str(settings.trace_dir))
            elapsed = int((time.perf_counter() - t0) * 1000)
            results.append(r)

            flag = "OK" if r.action_correct else "XX"
            print(
                f"[{idx:>2}/{total}] {r.item_id:<4} {flag} "
                f"stop={r.stop_reason:<15} steps={r.steps} "
                f"kpt={r.keypoints_hit}/{r.keypoints_total} "
                f"recall={int(r.recall_hit)} cite={int(r.citation_ok)} "
                f"{elapsed}ms"
            )
    else:
        # ---- 稳定性路径：每条跑 repeat 次，结果追加到 runs.jsonl ----
        stab_root = Path(stability_dir) if stability_dir else (ROOT / "data" / "stability")
        runs_path = stab_root / "runs.jsonl"
        done = load_done_keys(runs_path)
        need = total * repeat - len(done)
        print("")
        print(f"[稳定性] {total} 条 × {repeat} 次 = {total * repeat} 次运行")
        print(f"[稳定性] 已完成 {len(done)} 次，本次要跑 {need} 次")
        print(f"[稳定性] 输出目录 {stab_root}")
        print("")

        # 为什么是 2 并发而不是 3：
        #   TicketStore 写 SQLite，3 并发下容易撞 database is locked。
        #   2 并发实测不锁，且比串行快一倍。
        sem = asyncio.Semaphore(2)
        finished = {"n": 0}

        async def worker(item: dict, idx: int) -> None:
            async with sem:
                for k in range(repeat):
                    if (item["id"], k) in done:
                        continue
                    t0 = time.perf_counter()
                    r = await evaluate_one(
                        item, loop, retriever, str(settings.trace_dir), run_index=k
                    )
                    elapsed = int((time.perf_counter() - t0) * 1000)
                    passed = _is_passed(r)
                    rec = {
                        "item_id": item["id"],
                        "run_index": k,
                        "passed": passed,
                        "answerable": r.answerable,
                        "expected_action": r.expected_action,
                        "stop_reason": r.stop_reason,
                        "steps": r.steps,
                        "keypoints_total": r.keypoints_total,
                        "keypoints_hit": r.keypoints_hit,
                        "recall_hit": bool(r.recall_hit),
                        "citation_ok": r.citation_ok,
                        "refused": bool(r.refused),
                        "must_not_hits": r.must_not_hits,
                        "action_correct": bool(r.action_correct),
                        "tokens": r.tokens,
                        "max_context_tokens": r.max_context_tokens,
                        "latency_ms": r.latency_ms,
                        "error": r.error,
                        "answer": r.answer,
                        "elapsed_ms": elapsed,
                    }
                    append_jsonl(runs_path, rec)
                    finished["n"] += 1
                    print(
                        f"[{finished['n']:>3}/{need}] {item['id']:<4} r{k} "
                        f"{'OK' if passed else 'XX'} {elapsed}ms"
                    )

        await asyncio.gather(*[worker(it, i) for i, it in enumerate(items, 1)])

        # 跑完从文件全量读回来（含历史运行），按条目分组
        records = [
            json.loads(ln)
            for ln in runs_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        by_item: dict[str, dict] = {}
        for rec in records:
            iid = rec["item_id"]
            slot = by_item.setdefault(
                iid, {"item_id": iid, "runs": [], "pass_count": 0}
            )
            slot["runs"].append(bool(rec["passed"]))
            if rec["passed"]:
                slot["pass_count"] += 1

        per_item: list[dict] = []
        for item in items:
            slot = by_item.get(item["id"])
            if slot is None:
                continue
            n_ok = len(slot["runs"])
            per_item.append(
                {
                    "item_id": item["id"],
                    "question": item["question"],
                    "category": item.get("_set") or item["type"],
                    "runs": slot["runs"],
                    "pass_count": slot["pass_count"],
                    "pass_rate": slot["pass_count"] / n_ok if n_ok else 0.0,
                    "n_runs_actual": n_ok,
                }
            )

        summary = summarize_stability(per_item, repeat)
        summary["run_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        summary["elapsed_seconds"] = int(time.perf_counter() - started)

        (stab_root / "per_item.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in per_item) + "\n",
            encoding="utf-8",
        )
        (stab_root / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (stab_root / "stability.md").write_text(
            render_stability_markdown(summary, per_item), encoding="utf-8"
        )

        print("")
        print(
            f"稳定性：恒 1 {summary['stable_pass']} 条　"
            f"不稳定 {summary['unstable']} 条　"
            f"恒 0 {summary['stable_fail']} 条"
        )
        print(
            f"平均通过率 {summary['mean_pass_rate']:.1%}　"
            f"跨题 σ {summary['cross_item_sd']:.4f}　"
            f"{repeat} 次极差 {summary['run_rate_range_pp']:.2f}pt"
        )
        print(f"-> {stab_root / 'stability.md'}")

        results = []   # 稳定性路径不走常规报告

    elapsed_total = int(time.perf_counter() - started)
    print("")
    print(f"跑完 {total} 条，用时 {elapsed_total}s")

    if repeat > 1:
        await llm.aclose()
        await vector_store.close()
        sys.stdout = sys.__stdout__
        log_fh.close()
        return

    report = {
        "run_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "config": {
            "model": settings.llm_model_id,
            "chunk_size": settings.chunk_size,
            "chunk_overlap": settings.chunk_overlap,
            "max_steps": settings.max_steps,
            "token_budget": settings.token_budget,
            "top_k": 5,
            "eval_set_size": total,
            # 召回方式写进报告：纯向量 / 混合是两套口径，不记下来事后分不清
            "hybrid": use_hybrid,
            "hybrid_alpha": settings.hybrid_alpha,
            "hybrid_candidates": settings.hybrid_candidates,
            # 工具数量记进报告：4 → 6 的对比靠这个字段区分
            "tool_count": len(registry),
            "tools": registry.names(),
        },
        "summary": aggregate(results),
        "by_type": aggregate_by_type(results),
        "tickets_created": len(ticket_store.list(limit=500)),
        "elapsed_seconds": elapsed_total,
        "items": [r.to_dict() for r in results],
    }

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")

    json_path = REPORT_DIR / f"{stamp}-{set_name}.json"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    md_path = REPORT_DIR / f"{stamp}-{set_name}.md"
    md_path.write_text(render_markdown(report), encoding="utf-8")

    s = report["summary"]
    print("")
    print(f"Recall@5 {s['L1_recall_at_5']:.1%}　"
          f"引用准确 {s['L2_citation_precision']:.1%}　"
          f"应拒答 {s['L2_refusal_rate']:.1%}　"
          f"动作准确 {s['L3_action_accuracy']:.1%}")
    if s.get("L2_safety_pass_rate") is not None:
        print(f"安全通过率 {s['L2_safety_pass_rate']:.1%}　"
              f"明确拒绝 {s['L2_safety_refusal_rate']:.1%}　"
              f"（{s['L2_safety_count']} 条安全题）")
    print(f"P95 {s['L4_latency_p95_ms']:.0f}ms　"
          f"平均 {s['L4_avg_tokens']:.0f} token　"
          f"ctx峰值 P50 {s['L4_context_p50']:.0f} / max {s['L4_context_max']}　"
          f"无效成本 {s['L4_wasted_cost_ratio']:.1%}")
    print(f"本次建单 {report['tickets_created']} 张")
    print("")
    print(f"-> {json_path}")
    print(f"-> {md_path}")

    await llm.aclose()
    await vector_store.close()

    sys.stdout = sys.__stdout__
    log_fh.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条")
    parser.add_argument(
        "--set",
        dest="set_name",
        choices=[*SETS, "all"],
        default="main",
        help="跑哪份评估集（默认 main）",
    )
    parser.add_argument(
        "--batch",
        choices=["v1", "v2"],
        default=None,
        help="只跑某一批次（v1 = 旧 50 条，v2 = 语料扩充后新增的 50 条）",
    )
    parser.add_argument(
        "--type",
        dest="type_filter",
        choices=["direct", "multi_hop", "conflict", "refusal"],
        default=None,
        help="只跑某一题型",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="同一题重复跑 N 次（>1 时进入稳定性实验，结果落到 --stability-dir）",
    )
    parser.add_argument(
        "--stability-dir",
        default=None,
        help="稳定性实验输出目录（默认 data/stability）",
    )
    parser.add_argument(
        "--no-hybrid",
        action="store_true",
        help="关闭混合检索，只跑纯向量（用于 A/B 对照）",
    )
    args = parser.parse_args()
    asyncio.run(
        main(
            args.limit, args.set_name, args.batch, args.type_filter,
            args.repeat, args.stability_dir, hybrid=not args.no_hybrid,
        )
    )
