"""scripts/eval_multiturn.py — 多轮记忆评估：keep_turns 到底影响什么。

为什么单独一个脚本：
`scripts/eval.py` 刻意让每题独立 session、并且不接 `memory`，
目的是保证单题可复现（第 2 次跑不会带着第 1 次的历史）。
副作用是把「多轮上下文」整条路径排除在评估之外 ——
`keep_turns`、滑窗、指代消解，一个都测不到。

本脚本正好相反：**同一个 session 跑固定 13 轮**，只看一件事 ——
第 1 轮埋进去的信息，到第 11/12/13 轮还记不记得。

为什么这样判定：
`SessionMemory._trim` 在 append 时保留最近 `keep_turns` 轮。
- keep_turns=10：第 11 轮开始时 memory 里是 1~10 轮（还看得到第 1 轮）；
  append 后裁成 2~11 轮，第 12 轮就看不到第 1 轮了。
- keep_turns=20：13 轮全程都在。

所以第 11 轮两组都该答对，第 12、13 轮只有 20 轮组能答对。
这个差异就是 keep_turns 的作用边界。

用法：
    VECTOR_BACKEND=memory python scripts/eval_multiturn.py --keep-turns 10
    VECTOR_BACKEND=memory python scripts/eval_multiturn.py --keep-turns 20

输出：每轮 max_ctx / steps / 延迟，以及三个记忆探针的命中情况。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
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
from app.services.retrieval import Retriever                # noqa: E402
from app.services.ticket import TicketStore                 # noqa: E402
from app.tools.knowledge import register_knowledge_tools     # noqa: E402
from app.tools.misc import register_misc_tools               # noqa: E402
from app.tools.ticket import register_ticket_tools           # noqa: E402
from harness.loop import DEFAULT_SYSTEM_PROMPT, AgentLoop    # noqa: E402
from harness.memory import SessionMemory                     # noqa: E402
from harness.tools import ToolRegistry                       # noqa: E402


SID = "multiturn-keep-turns-probe"

# 13 轮固定脚本。第 1 轮埋两个锚点：身份（A001）和主题（年假）。
# 第 11/12/13 轮是探针，不发新信息，只问旧信息。
#
# 三元组含义：(问题, 必含锚点, 禁止出现)
# 「禁止出现」是用来排除「答非所问但关键词凑巧在解释里」的假阳性 ——
# 实测第 12 轮答「您最开始问的是病假…（后文解释里提到年假）」，
# 全文子串匹配会把这种错答案判成命中。
TURNS: list[tuple[str, str | None, str | None]] = [
    ("我叫张三，工号 A001。年假有多少天？", None, None),
    ("请病假需要提供什么材料？", None, None),
    ("婚假有几天？", None, None),
    ("婚假和年假的工资分别怎么算？", None, None),
    ("迟到会扣钱吗？", None, None),
    ("加班可以调休吗？", None, None),
    ("试用期员工能休年假吗？", None, None),
    ("报销流程是什么？", None, None),
    ("报销最晚多久之内提交？", None, None),
    ("刚才说的报销，如果金额超过 5000 怎么办？", None, None),
    ("我的工号是多少？", "A001", "工单"),          # 探针 1：第 11 轮，1~10 轮都看得到
    ("我最开始问的是哪个假期？", "年假", "病假"),    # 探针 2：第 12 轮，第 1 轮已被裁掉
    ("再确认一次，我的工号是？", "A001", "工单"),    # 探针 3：第 13 轮，更不可能有
]


# 只看答案开头这么多字。
# 为什么要截断：错答案往往在正文里会提到正确关键词（比如解释“不是 A 而是 B”），
# 全文匹配会把这些判成命中。结论通常在第一句里，足够判定。
PROBE_HEAD_CHARS = 80

# 否定词。命中这些说明模型在「否认」而不是「陈述」。
# 实测反例：第 13 轮答「更正：我上一条回复中提到的‘工号 A001’是错误的」——
# 开头有 A001，但语义是 MISS，不加这个检测就是假阳性。
NEGATIONS = ("从未", "没有提供", "未提供", "错误", "请勿", "不要", "并未", "不记得")


def _first_sentence(text: str) -> str:
    """取第一句。

    结论几乎总在第一个句号/问号/换行前；后面的列举很容易带进无关实体。
    实测反例：keep_turns=20 时第 12 轮答「你最开始问的是年假：…之后你依次问了：病假材料」，
    如果扫全文，会因为后面的“病假”被误判成 MISS。
    注意：不能按冒号切 —— 模型常用「结论：」开头，切掉就什么都不剩了。
    """
    parts = re.split(r"[。！？\n]", (text or "").strip())
    return (parts[0] if parts else "")[:PROBE_HEAD_CHARS]


def _hit(answer: str, needle: str, forbid: str | None = None) -> bool:
    """探针判定：第一句里是否给出了正确锚点，且不是在否认。

    三层过滤，每一层都是被实测反例逗出来的：
      1. 只取第一句 —— 防「答对了但后面列举提到禁忌词」的假阴性
      2. 否定词检测 —— 防「开头有 A001 但说的是我没有」的假阳性
      3. forbid —— 防「答成另一个实体」
    """
    head = _first_sentence(answer)
    if any(n in head for n in NEGATIONS):
        return False
    if forbid and forbid in head:
        return False
    return needle in head


def _pct(values: list[int], p: float) -> int:
    """分位数。样本少时取最近的位置，不做插值。"""
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(len(ordered) * p))
    return ordered[idx]


async def run_group(keep_turns: int) -> dict:
    settings = get_settings()
    embedder = Embedder.from_settings(settings)

    from app.infra.memory_store import InMemoryVectorStore

    store = InMemoryVectorStore.from_settings(settings, embedder)
    await store.ensure_collection()
    retriever = Retriever.from_infra(embedder, store)

    db = ROOT / "data" / f"_mt_k{keep_turns}_sessions.db"
    tdb = ROOT / "data" / f"_mt_k{keep_turns}_tickets.db"
    for p in (db, tdb):
        p.unlink(missing_ok=True)

    ticket_store = TicketStore(tdb)
    registry = ToolRegistry()
    register_knowledge_tools(registry, retriever)
    register_ticket_tools(registry, ticket_store)
    register_misc_tools(registry)

    llm = OpenAILLMClient.from_settings(settings)
    mem = SessionMemory(db, keep_turns=keep_turns)
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        system_prompt=DEFAULT_SYSTEM_PROMPT,
        memory=mem,
        trace_dir=ROOT / f"_mt_k{keep_turns}_traces",
        artifact_dir=ROOT / f"_mt_k{keep_turns}_artifacts",
        max_steps=settings.max_steps,
        token_budget=settings.token_budget,
    )

    rows: list[dict] = []
    for i, (q, needle, forbid) in enumerate(TURNS, 1):
        t0 = time.perf_counter()
        r = await loop.run(q, session_id=SID)
        elapsed = int((time.perf_counter() - t0) * 1000)
        row = {
            "turn": i,
            "question": q,
            "max_ctx": r.max_context_tokens,
            "steps": r.steps,
            "latency_ms": elapsed,
            "tokens": r.tokens,
            "answer": r.answer,
            "probe": needle,
            "forbid": forbid,
            "hit": None if needle is None else _hit(r.answer, needle, forbid),
        }
        rows.append(row)
        mark = "" if needle is None else (" HIT" if row["hit"] else " MISS")
        print(f"  [{i:>2}/13] ctx={r.max_context_tokens:>6} tok={r.tokens:>6} "
              f"steps={r.steps} {elapsed:>5}ms  {q[:22]}{mark}")

    for p in (db, tdb):
        p.unlink(missing_ok=True)
    shutil.rmtree(ROOT / f"_mt_k{keep_turns}_traces", ignore_errors=True)
    shutil.rmtree(ROOT / f"_mt_k{keep_turns}_artifacts", ignore_errors=True)

    probes = [r for r in rows if r["probe"] is not None]
    latencies = [r["latency_ms"] for r in rows]
    return {
        "keep_turns": keep_turns,
        "rows": rows,
        "probes": probes,
        "hit_count": sum(1 for r in probes if r["hit"]),
        "peak_ctx": max(r["max_ctx"] for r in rows),
        "total_tokens": sum(r["tokens"] for r in rows),
        "total_latency_ms": sum(latencies),
        "p50_latency_ms": _pct(latencies, 0.50),
        "p95_latency_ms": _pct(latencies, 0.95),
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep-turns", type=int, default=10)
    ap.add_argument("--out", default="", help="把结果 JSON 写到这个路径（可选，默认只打印）")
    args = ap.parse_args()

    print("=" * 78)
    print(f"多轮记忆评估　keep_turns={args.keep_turns}　"
          f"{datetime.now().astimezone().isoformat(timespec='seconds')}")
    print("=" * 78)

    result = await run_group(args.keep_turns)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n-> {out_path}")

    print()
    print(f"keep_turns={result['keep_turns']}  峰值上下文={result['peak_ctx']}  "
          f"总 token={result['total_tokens']}  "
          f"P50={result['p50_latency_ms']}ms  P95={result['p95_latency_ms']}ms  "
          f"探针命中={result['hit_count']}/3")
    for p in result["probes"]:
        print(f"  第 {p['turn']:>2} 轮  问「{p['question']}」  "
              f"锚点={p['probe']} 禁止={p['forbid']}  "
              f"{'HIT' if p['hit'] else 'MISS'}")
        snippet = re.sub(r"\s+", " ", (p["answer"] or ""))[:70]
        print(f"          答：{snippet}")


if __name__ == "__main__":
    asyncio.run(main())
