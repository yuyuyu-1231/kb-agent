r"""扫 hybrid_alpha：主集 181 条 + 表格 15 条，纯检索、不花钱。

## 为什么要有这个脚本

把混合检索接进主线后，主集 181 条出现了一个反直觉的结果：
Recall@5 -1.3pt、MRR -4pt——**BM25 把"含关键词的兄弟块"顶上来，把标注块挤下去了**。
不是混合检索没用，是权重没调对。所以这里只跑检索层（不调 LLM），
把 alpha 从 0（纯 BM25）到 1（纯向量）扫一遍，看主集与表格集分别在哪儿最优点。

## 指标

- 主集：Recall@5 / MRR（按 expected_sources 的 chunk_index 对齐，与 eval.py 同口径）
- 表格集：Recall@5（按 doc_id + page_no 对齐）+ kp_retrieval + 行绑定

跑法：
    python scripts/sweep_hybrid_alpha.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import get_settings  # noqa: E402
from app.infra.embedding import Embedder  # noqa: E402
from app.services.evaluation import match_key_point  # noqa: E402
from app.services.retrieval import Retriever  # noqa: E402
from scripts.verify_table_ab import ListStore, build_retriever  # noqa: E402

DATA = ROOT / "data"
MAIN_SETS = ["eval_set.jsonl", "eval_robust.jsonl", "eval_oral.jsonl"]
TABLE_SETS = ["eval_tables.jsonl", "eval_wide.jsonl"]
ALPHAS = [0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 1.0]


def load(names: list[str]) -> list[dict]:
    items: list[dict] = []
    for name in names:
        path = DATA / name
        if not path.exists():
            continue
        items.extend(
            json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()
        )
    return items


def row_units(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def binding_hit(texts: list[str], binding: list[str]) -> bool:
    for text in texts:
        for unit in row_units(text):
            if all(tok in unit for tok in binding):
                return True
    return False


async def eval_main(retriever: Retriever, items: list[dict]) -> tuple[float, float, int]:
    hits, rr, n = 0, 0.0, 0
    for item in items:
        expected = [
            s["chunk_index"] for s in item["expected_sources"]
            if s.get("chunk_index") is not None
        ]
        if not expected:
            continue      # safety / 表格题不在这一组
        n += 1
        top = await retriever.search(item["question"], top_k=5)
        got = [h.get("chunk_index") for h in top]
        for rank, ci in enumerate(got, start=1):
            if ci in expected:
                hits += 1
                rr += 1.0 / rank
                break
    return hits / n if n else 0.0, rr / n if n else 0.0, n


async def eval_tables(retriever: Retriever, items: list[dict]) -> tuple[float, float, float]:
    recall, kp, bind, n = 0, 0.0, 0.0, 0
    for item in items:
        n += 1
        top = await retriever.search(item["question"], top_k=5)
        texts = [h["text"] for h in top]
        pages = {s["page_no"] for s in item["expected_sources"]}
        docs = {s["doc_id"] for s in item["expected_sources"]}
        if any(h["doc_id"] in docs and h.get("page_no") in pages for h in top):
            recall += 1
        joined = "\n".join(texts)
        flags = [match_key_point(joined, k) for k in item["key_points"]]
        kp += sum(flags) / len(flags) if flags else 0.0
        binds = item.get("bindings") or []
        if binds:
            bind += sum(binding_hit(texts, b) for b in binds) / len(binds)
    return recall / n, kp / n, bind / n


async def main() -> None:
    settings = get_settings()
    embedder = Embedder.from_settings(settings)
    main_items = load(MAIN_SETS)
    table_items = load(TABLE_SETS)
    print(f"主集可评 {len(main_items)} 条，表格 {len(table_items)} 条\n")

    # 两种 ingest 各建一次索引（表格题的对照要看结构化前后）
    retriever_md, stats_md = await build_retriever(embedder, "markdown", hybrid=False)
    retriever_off, _ = await build_retriever(embedder, "off", hybrid=False)

    def clone(base: Retriever, alpha: float, hybrid: bool, candidates: int = 20) -> Retriever:
        return Retriever(
            embedder=embedder,
            store=base.store,          # type: ignore[arg-type]
            hybrid_enabled=hybrid,
            hybrid_alpha=alpha,
            hybrid_candidates=candidates,
        )

    print("| alpha | 主集 Recall@5 | 主集 MRR | 窄表 kp | 宽表 kp | 窄表绑定 | 宽表绑定 |")
    print("|---|---|---|---|---|---|---|")
    for alpha in ALPHAS:
        r = clone(retriever_md, alpha, hybrid=alpha < 1.0)
        mr, mrr, _ = await eval_main(r, main_items)
        narrow = [i for i in table_items if i["id"].startswith("T")]
        wide = [i for i in table_items if i["id"].startswith("W")]
        _, kp_n, bind_n = await eval_tables(r, narrow)
        _, kp_w, bind_w = await eval_tables(r, wide)
        label = "1.0（纯向量）" if alpha == 1.0 else ("0.0（纯BM25）" if alpha == 0.0 else f"{alpha}")
        print(f"| {label} | {mr:.4f} | {mrr:.4f} | {kp_n:.3f} | {kp_w:.3f} | "
              f"{bind_n:.3f} | {bind_w:.3f} |")

    # 附：结构化前（off ingest）在纯向量下的表现，作为对照锚点
    mr, mrr, _ = await eval_main(clone(retriever_off, 1.0, hybrid=False), main_items)
    print(f"\n对照（off ingest + 纯向量）：主集 Recall@5 {mr:.4f} / MRR {mrr:.4f}；"
          f"chunk 数 {stats_md['chunks']} vs {len(retriever_off.store.points)}")

    # ---- 第二轮：固定 alpha，改候选池大小 ----
    # 假设：主集退化来自“BM25 独有的候选没有向量分（记 0）”这一不对称。
    # 把候选池放大到接近全库，两边都有分，融合才是真正的加权。
    print("\n| alpha | 候选 | 主集 Recall@5 | 主集 MRR | 窄表 kp | 宽表 kp | 窄表绑定 | 宽表绑定 |")
    print("|---|---|---|---|---|---|---|---|")
    narrow = [i for i in table_items if i["id"].startswith("T")]
    wide = [i for i in table_items if i["id"].startswith("W")]
    for alpha in (0.6, 0.7, 0.8):
        for cand in (20, 40):
            r = clone(retriever_md, alpha, hybrid=True, candidates=cand)
            mr, mrr, _ = await eval_main(r, main_items)
            _, kp_n, bind_n = await eval_tables(r, narrow)
            _, kp_w, bind_w = await eval_tables(r, wide)
            print(f"| {alpha} | {cand} | {mr:.4f} | {mrr:.4f} | {kp_n:.3f} | {kp_w:.3f} | "
                  f"{bind_n:.3f} | {bind_w:.3f} |")


if __name__ == "__main__":
    asyncio.run(main())
