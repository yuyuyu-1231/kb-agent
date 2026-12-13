r"""Contextual Retrieval A/B：同一批 chunk，只差"有没有 LLM 补的前缀"。

## 口径

- 两种 ingest 都不变（表格结构化 + 逐行白话 + 切片），块数/页码/chunk_index 完全一致；
- 两臂都用**生产检索配置**（混合检索 alpha=0.8 / 候选 40 / top_k=5）；
- 唯一变量：块文本前面有没有那句"出身说明"。

## 指标

- 主集（eval_set + robust + oral，175 条可评）：Recall@5 / MRR（按 chunk_index）
- 表格（eval_tables + eval_wide，15 条）：page 召回 / 关键点覆盖 / 行绑定

跑法：
    python scripts/verify_contextual_ab.py            # 首次会调 88 次 LLM（有缓存）
    python scripts/verify_contextual_ab.py --samples 0   # 不看样例
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import get_settings  # noqa: E402
from app.infra.embedding import Embedder  # noqa: E402
from app.infra.llm import OpenAILLMClient  # noqa: E402
from app.services.contextual import Contextualizer  # noqa: E402
from app.services.evaluation import match_key_point  # noqa: E402
from app.services.ingest import parse_pdf  # noqa: E402
from app.services.retrieval import Retriever  # noqa: E402
from scripts.verify_table_ab import ListStore  # noqa: E402

CORPUS = ROOT / "data" / "corpus"
DATA = ROOT / "data"
CACHE = DATA / "cache" / "contextual"
MAIN_SETS = ["eval_set.jsonl", "eval_robust.jsonl", "eval_oral.jsonl"]
TABLE_SETS = ["eval_tables.jsonl", "eval_wide.jsonl"]
ALPHA = 0.8
CANDIDATES = 40


def load(names: list[str]) -> list[dict]:
    items: list[dict] = []
    for name in names:
        p = DATA / name
        if p.exists():
            items.extend(
                json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()
            )
    return items


async def build_chunks() -> list[dict]:
    chunks: list[dict] = []
    for pdf in sorted(CORPUS.glob("*.pdf")):
        cs, _ = await asyncio.to_thread(parse_pdf, pdf, chunk_size=400, overlap=80)
        for c in cs:
            c["doc_id"] = pdf.stem
            c["doc_name"] = pdf.stem
        chunks.extend(cs)
    return chunks


def make_retriever(embedder: Embedder, chunks: list[dict], vectors: list[list[float]]) -> Retriever:
    points = [dict(c, vector=v) for c, v in zip(chunks, vectors)]
    return Retriever(
        embedder=embedder,
        store=ListStore(points),  # type: ignore[arg-type]
        hybrid_enabled=True,
        hybrid_alpha=ALPHA,
        hybrid_candidates=CANDIDATES,
    )


async def eval_main(retriever: Retriever, items: list[dict]) -> tuple[float, float, int]:
    hits = rr = 0.0
    n = 0
    for item in items:
        expected = [
            s["chunk_index"] for s in item["expected_sources"]
            if s.get("chunk_index") is not None
        ]
        if not expected:
            continue
        n += 1
        top = await retriever.search(item["question"], top_k=5)
        got = [h.get("chunk_index") for h in top]
        for rank, ci in enumerate(got, start=1):
            if ci in expected:
                hits += 1
                rr += 1.0 / rank
                break
    return hits / n, rr / n, n


async def eval_tables(retriever: Retriever, items: list[dict]) -> tuple[float, float, float]:
    rec = kp = bind = 0.0
    for item in items:
        top = await retriever.search(item["question"], top_k=5)
        texts = [h["text"] for h in top]
        pages = {s["page_no"] for s in item["expected_sources"]}
        docs = {s["doc_id"] for s in item["expected_sources"]}
        if any(h["doc_id"] in docs and h.get("page_no") in pages for h in top):
            rec += 1
        joined = "\n".join(texts)
        flags = [match_key_point(joined, k) for k in item["key_points"]]
        kp += sum(flags) / len(flags) if flags else 0.0
        binds = item.get("bindings") or []
        if binds:
            hit = 0
            for b in binds:
                if any(all(tok in ln for tok in b) for t in texts for ln in t.splitlines()):
                    hit += 1
            bind += hit / len(binds)
    n = len(items)
    return rec / n, kp / n, bind / n


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=6, help="打印几条前缀样例")
    args = ap.parse_args()

    settings = get_settings()
    embedder = Embedder.from_settings(settings)
    llm = OpenAILLMClient.from_settings(settings)

    t0 = time.perf_counter()
    plain = await build_chunks()
    print(f"构建 chunk：{len(plain)} 个（{len({c['doc_id'] for c in plain})} 份文档）")

    # ---- 生成前缀（带缓存）----
    by_doc: dict[str, list[dict]] = {}
    for c in plain:
        by_doc.setdefault(c["doc_id"], []).append(c)

    enriched = [dict(c) for c in plain]
    by_doc2: dict[str, list[dict]] = {}
    for c in enriched:
        by_doc2.setdefault(c["doc_id"], []).append(c)

    ctx = Contextualizer(llm, cache_dir=CACHE)
    print(f"生成语境前缀（缓存目录 {CACHE}）…")
    for doc_id, cs in by_doc2.items():
        doc_text = "\n".join(c["text"] for c in by_doc[doc_id])
        await ctx.enrich(doc_id, doc_text, cs)
    gen_s = time.perf_counter() - t0

    filled = [c for c in enriched if c.get("contextual")]
    lens = [len(c["contextual"]) for c in filled]
    print(
        f"完成：{len(filled)}/{len(enriched)} 块有前缀，"
        f"缓存命中 {ctx.stats['cache_hit']}，新生成 {ctx.stats['generated']}，"
        f"失败 {ctx.stats['failed']}，耗时 {gen_s:.0f}s"
    )
    if lens:
        print(f"前缀长度：min {min(lens)} / avg {sum(lens)//len(lens)} / max {max(lens)} 字")

    if args.samples:
        print("\n---- 前缀样例 ----")
        shown = 0
        for c in enriched:
            if c.get("contextual") and shown < args.samples:
                print(f"[{c['doc_id']} p{c['page_no']}] {c['contextual']}")
                shown += 1

    # ---- 两条索引 ----
    print("\n建索引 & 评估 …")
    v_plain = await embedder.embed_passages([c["text"] for c in plain])
    v_ctx = await embedder.embed_passages([c["text"] for c in enriched])
    r_plain = make_retriever(embedder, plain, v_plain)
    r_ctx = make_retriever(embedder, enriched, v_ctx)

    main_items = load(MAIN_SETS)
    table_items = load(TABLE_SETS)

    a_rec, a_mrr, n = await eval_main(r_plain, main_items)
    b_rec, b_mrr, _ = await eval_main(r_ctx, main_items)
    a_tr, a_kp, a_bind = await eval_tables(r_plain, table_items)
    b_tr, b_kp, b_bind = await eval_tables(r_ctx, table_items)

    print(f"\n| 口径 | 无前缀 | 有前缀 | 差值 |")
    print("|---|---|---|---|")
    for name, a, b in (
        (f"主集 Recall@5（n={n}）", a_rec, b_rec),
        (f"主集 MRR（n={n}）", a_mrr, b_mrr),
        ("表格 page 召回（n=15）", a_tr, b_tr),
        ("表格 关键点覆盖", a_kp, b_kp),
        ("表格 行绑定", a_bind, b_bind),
    ):
        print(f"| {name} | {a:.4f} | {b:.4f} | {b - a:+.4f} |")

    await llm.aclose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
