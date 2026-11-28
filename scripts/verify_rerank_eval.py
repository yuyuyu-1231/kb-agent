"""scripts/verify_rerank_eval.py — 用 151 条评估集对比"开/关重排"的 Recall@5。

为什么不用 Qdrant：

    Docker Desktop 在这台机器上需要 GUI 交互才能起稳，脚本里拉不起来。
    但 Recall@5 只取决于"分块 + 向量 + 排序"，和存储引擎无关：
    用 parse_pdf 复现入库时的分块（chunk_index 与评估集的 expected_sources 对齐），
    再用真 Embedder 编码、本地算余弦，等价于 Qdrant 的一次 search。

    两个模型都是真的，分块逻辑是同一份代码（app/services/ingest.py）。

为什么只算 Recall@5：

    引用准确率和 P95 都要真调 LLM（151 条 × 2 组 × 十几秒 = 50-100 分钟），
    而且烧 token。Recall@5 是纯检索指标，151 条 × 2 组约 2-3 分钟，先把它跑出来。

用法：
    python scripts/verify_rerank_eval.py
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from app.core.config import get_settings  # noqa: E402
from app.infra.embedding import Embedder  # noqa: E402
from app.services.ingest import parse_pdf  # noqa: E402
from app.services.rerank import Reranker  # noqa: E402

TOP_K = 5
RECALL_K = 20


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb + 1e-9)


def load_eval_sets(data_dir: Path) -> list[dict]:
    """读四个评估文件，合并成一份。

    eval_oral.jsonl 是 30 条口语化变体（scripts/gen_eval_oral.py 生成），
    它的 expected_sources 照抄原题，所以 Recall 的判定标准和其他文件一致。
    """
    items: list[dict] = []
    for name in ("eval_set.jsonl", "eval_robust.jsonl", "eval_safety.jsonl", "eval_oral.jsonl"):
        path = data_dir / name
        if not path.exists():
            print(f"  ⚠ 缺文件 {path}（跳过）")
            continue
        n0 = len(items)
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        print(f"  {name}: +{len(items) - n0} 条")
    return items


def normalize_sources(raw: object) -> list[dict]:
    """把 expected_sources 统一成 list。

    实测两种形状都有：
      - 单来源是 dict：{"doc_id": "员工手册", "chunk_index": 5, ...}
      - 多来源是 list：[{"doc_id": ..., "chunk_index": ...}, {...}]
    Recall 的判定是“命中任意一个来源就算命中”，所以要统一成 list 再逐个比。
    """
    if isinstance(raw, dict) and raw:
        return [raw]
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    return []


async def main() -> int:
    settings = get_settings()
    data_dir = Path(settings.data_dir)
    corpus = data_dir / "corpus"

    # ---------------------------------------------------------------- 1. 分块
    print("=" * 72)
    print("1. 复现入库分块（同一份 parse_pdf，chunk_index 与评估集对齐）")
    pdfs = sorted(corpus.glob("*.pdf"))
    extra_dir = data_dir / "corpus_extra"
    extra_pdfs = sorted(extra_dir.glob("*.pdf")) if extra_dir.exists() else []
    if extra_pdfs:
        print(f"  额外语料：{len(extra_pdfs)} 份（来自 corpus_extra）")
        pdfs = pdfs + extra_pdfs
    if not pdfs:
        print(f"  ✗ {corpus} 下没有 PDF")
        return 1

    all_chunks: list[dict] = []
    for pdf in pdfs:
        t0 = time.perf_counter()
        chunks, _parsed = await asyncio.to_thread(
            parse_pdf, pdf, chunk_size=settings.chunk_size, overlap=settings.chunk_overlap
        )
        # parse_pdf 不写 doc_id（入库时由 ingest_corpus.py 用 pdf.stem 补上），
        # 这里手动补，才能和评估集的 expected_sources.doc_id 对上。
        for c in chunks:
            c["doc_id"] = pdf.stem
        all_chunks.extend(chunks)
        print(f"  {pdf.name}: {len(chunks)} chunks  {(time.perf_counter() - t0):.1f}s")
    print(f"  合计 {len(all_chunks)} chunks")

    # ---------------------------------------------------------------- 2. 编码
    print("\n2. 编码全部 chunk（真 Embedder）")
    embedder = Embedder.from_settings(settings)
    t0 = time.perf_counter()
    chunk_vecs = await embedder.embed_passages([c["text"] for c in all_chunks])
    print(f"  ✓ {len(chunk_vecs)} 条向量  {(time.perf_counter() - t0) * 1000:.0f}ms")

    # ---------------------------------------------------------------- 3. 评估集
    items = load_eval_sets(data_dir)
    print(f"\n3. 评估集：{len(items)} 条")
    answerable = [it for it in items if it.get("expected_sources")]
    print(f"   其中有 expected_sources 的：{len(answerable)} 条（其余是应拒答/应建单）")

    # ---------------------------------------------------------------- 4. 重排器
    print("\n4. 加载重排器")
    t0 = time.perf_counter()
    reranker = Reranker.from_settings(settings)
    warm = await reranker.warmup()
    print(f"  ✓ {settings.rerank_model if hasattr(settings, 'rerank_model') else 'BAAI/bge-reranker-v2-m3-int8'}"
          f"  {(time.perf_counter() - t0):.1f}s  自检={warm['ok']}")

    # ---------------------------------------------------------------- 5. 对比
    print("\n" + "=" * 72)
    print(f"5. 逐条对比 Recall@{TOP_K}（关闭重排 vs 开启重排）")
    print("=" * 72)

    hit_off = 0
    hit_on = 0
    lat_off: list[float] = []
    lat_on: list[float] = []

    for i, it in enumerate(answerable, 1):
        q = it.get("question") or ""
        sources = normalize_sources(it.get("expected_sources"))
        if not q or not sources:
            continue

        qv = await embedder.embed_query(q)
        scored = [
            {
                "doc_id": str(c.get("doc_id") or ""),
                "chunk_index": c.get("chunk_index"),
                "text": c.get("text", ""),
                "_v": v,
            }
            for c, v in zip(all_chunks, chunk_vecs)
        ]
        for s in scored:
            s["score"] = cosine(qv, s.pop("_v"))
        scored.sort(key=lambda x: x["score"], reverse=True)

        def is_hit(hs: list[dict]) -> bool:
            """命中任意一个期望来源就算命中。"""
            got = {(h["doc_id"], h["chunk_index"]) for h in hs}
            return any(
                (str(s.get("doc_id") or ""), s.get("chunk_index")) in got
                for s in sources
            )

        # 关闭重排
        t0 = time.perf_counter()
        top_off = scored[:TOP_K]
        lat_off.append((time.perf_counter() - t0) * 1000)
        if is_hit(top_off):
            hit_off += 1

        # 开启重排
        t0 = time.perf_counter()
        cand = scored[:RECALL_K]
        top_on = await reranker.rerank(q, cand, top_k=TOP_K)
        lat_on.append((time.perf_counter() - t0) * 1000)
        if is_hit(top_on):
            hit_on += 1

        if i % 20 == 0:
            print(f"  … 已处理 {i}/{len(answerable)}")

    n = len(answerable)
    print("\n" + "=" * 72)
    print("结果")
    print("=" * 72)
    print(f"  样本数：{n}")
    print(f"  Recall@{TOP_K}  关闭重排：{hit_off}/{n} = {hit_off / n * 100:.1f}%")
    print(f"  Recall@{TOP_K}  开启重排：{hit_on}/{n} = {hit_on / n * 100:.1f}%")
    print(f"  变化：{hit_on - hit_off:+d} 条")
    print()
    if lat_on:
        p50 = statistics.median(lat_on)
        p95 = sorted(lat_on)[int(len(lat_on) * 0.95) - 1]
        print(f"  重排耗时（仅 rerank，不含 embed 与生成）：")
        print(f"    P50 {p50:.0f}ms   P95 {p95:.0f}ms   平均 {statistics.mean(lat_on):.0f}ms")
    print(f"  检索耗时（关闭重排，仅排序）：平均 {statistics.mean(lat_off):.2f}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
