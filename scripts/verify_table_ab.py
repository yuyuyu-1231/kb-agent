r"""表格结构化 A/B：4 组对照，把「结构化」和「召回方式」两个变量分开。

    A  off      + 向量    改造前：表格被 pymupdf 压平
    B  markdown + 向量    只加表格结构化
    C  off      + 混合    只加 BM25 混合检索
    D  markdown + 混合    结构化 + 混合检索

## 为什么必须是 2x2 而不是简单的 A/B

实测发现（见 docs/TABLES.md）**光加结构化会掉召回**——bge-small 这类
bi-encoder 对竖线表格不敏感，markdown 表格块与 query 的余弦只有 0.53，
而压平版本反而 0.64。只跑 A/B 会得出"表格结构化没用"的错误结论，
真正的原因是"结构化把块变得对稠密向量更不友好，而召回层还没能力处理结构"。

2x2 之后可以分别归因：
    A -> B   只改结构化，召回方式固定      => 结构化的净效果
    A -> C   只改召回，结构化固定          => 混合检索的净效果
    C -> D   混合检索下再开结构化          => 结构化在"召回够用"时的价值

## 为什么直接跑生产 Retriever

以前这个脚本自己实现了一套 min-max 融合，结果和 `app/services/retrieval.py`
里上线的实现是两份代码——实验数字与线上行为可能悄悄分叉。
现在用 `ListStore` 把实验 chunk 伪装成向量库，**直接构造生产的 Retriever**：
hybrid 开关、候选并集、归一化融合全走同一份代码。

## 指标

- recall@5：top-5 里是否命中 expected_sources 的 doc + page
- kp_retrieval / kp_answer：key_points 在检索文本 / 答案里的覆盖率
- binding_rate：binding 的多个 token 是否出现在**同一个行单元**里
  （压平语料里每个单元格各占一行，必然判失败——量的正是"结构还在不在"）
- 幻觉：must_not 命中数

跑法：
    python scripts/verify_table_ab.py            # 4 组，含 LLM 生成
    python scripts/verify_table_ab.py --no-llm   # 只跑检索层
    python scripts/verify_table_ab.py --eval data/eval_wide.jsonl   # 只跑宽表 7 题
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import get_settings  # noqa: E402
from app.infra.embedding import Embedder  # noqa: E402
from app.infra.llm import OpenAILLMClient  # noqa: E402
from app.infra.memory_store import _cosine  # noqa: E402
from app.services.evaluation import find_must_not, match_key_point  # noqa: E402
from app.services.ingest import parse_pdf  # noqa: E402
from app.services.retrieval import Retriever  # noqa: E402

CORPUS = ROOT / "data" / "corpus"
# 两份评估集：
#   eval_tables.jsonl —— 3 列窄表（行序压平后仍可复原）
#   eval_wide.jsonl   —— 6-8 列宽表（纵向合并 + 单元格内换行）
EVALS = [ROOT / "data" / "eval_tables.jsonl", ROOT / "data" / "eval_wide.jsonl"]
REPORT_DIR = ROOT / "data" / "reports"
TOP_K = 5
# 与 settings 的默认值保持一致（见 app/core/config.py 里的说明）：
# alpha=0.8 / 候选=40 是扫参后既能保住主集、又能拿下表格的配置。
ALPHA = 0.8
CANDIDATES = 40

ARMS = [
    ("A_off_vec", "off", False),
    ("B_md_vec", "markdown", False),
    ("C_off_hybrid", "off", True),
    ("D_md_hybrid", "markdown", True),
]

SYSTEM_PROMPT = (
    "你是企业制度问答助手。只能依据【资料】回答，资料里没有的信息必须直说没有，"
    "不得编造。答案控制在 80 字以内；涉及金额、天数必须写出具体数字。"
)


# --------------------------------------------------------------------------- #
# 把实验 chunk 列表伪装成向量库，好让实验直接跑生产 Retriever
# --------------------------------------------------------------------------- #

class ListStore:
    """最小向量库适配器：接口与 QdrantStore 对齐（search / scroll_all / count）。

    只实现 Retriever 用到的四个东西。余弦用 memory_store._cosine，
    与 InMemoryVectorStore 同口径。
    """

    collection = "table_ab"
    dim = 512

    def __init__(self, points: list[dict[str, Any]]) -> None:
        self.points = points

    async def count(self) -> int:
        return len(self.points)

    async def search(
        self,
        vector: list[float],
        *,
        top_k: int = 5,
        doc_name: str | None = None,
        score_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        scored: list[tuple[float, dict[str, Any]]] = []
        for p in self.points:
            if doc_name and p.get("doc_name") != doc_name:
                continue
            s = _cosine(vector, p["vector"])
            if score_threshold is not None and s < score_threshold:
                continue
            scored.append((s, p))
        scored.sort(key=lambda x: -x[0])
        return [dict(p, score=s) for s, p in scored[:top_k]]

    async def scroll_all(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        return [{k: v for k, v in p.items() if k != "vector"} for p in self.points]


async def build_retriever(
    embedder: Embedder, table_mode: str, hybrid: bool
) -> tuple[Retriever, dict]:
    chunks: list[dict[str, Any]] = []
    stats: dict[str, Any] = {"docs": 0, "tables": 0, "by_doc": {}}
    for pdf in sorted(CORPUS.glob("*.pdf")):
        cs, parsed = await asyncio.to_thread(
            parse_pdf, pdf, chunk_size=400, overlap=80, table_mode=table_mode
        )
        for c in cs:
            # 与 InMemoryVectorStore 口径一致：doc_id / doc_name 都用文件名（不含扩展名）
            c["doc_id"] = pdf.stem
            c["doc_name"] = pdf.stem
        chunks.extend(cs)
        stats["docs"] += 1
        stats["tables"] += parsed.tables
        stats["by_doc"][pdf.stem] = len(cs)

    vectors = await embedder.embed_passages([c["text"] for c in chunks])
    points = [dict(c, vector=v) for c, v in zip(chunks, vectors)]
    stats["chunks"] = len(points)

    retriever = Retriever(
        embedder=embedder,
        store=ListStore(points),  # type: ignore[arg-type]
        hybrid_enabled=hybrid,
        hybrid_alpha=ALPHA,
        hybrid_candidates=CANDIDATES,
    )
    return retriever, stats


# --------------------------------------------------------------------------- #
# 指标
# --------------------------------------------------------------------------- #

def row_units(text: str) -> list[str]:
    """行单元：markdown 表里一行就是一单元；压平后每个单元格各占一行。"""
    return [line for line in text.splitlines() if line.strip()]


def binding_hit(chunks: list[dict[str, Any]], binding: list[str]) -> bool:
    for c in chunks:
        for unit in row_units(c["text"]):
            if all(token in unit for token in binding):
                return True
    return False


async def evaluate_item(
    item: dict[str, Any],
    retriever: Retriever,
    llm: OpenAILLMClient | None,
) -> dict[str, Any]:
    hits = await retriever.search(item["question"], top_k=TOP_K)
    joined = "\n".join(h["text"] for h in hits)

    pages = {s["page_no"] for s in item["expected_sources"]}
    docs = {s["doc_id"] for s in item["expected_sources"]}
    recall_hit = any(h["doc_id"] in docs and h.get("page_no") in pages for h in hits)

    kp_flags = [match_key_point(joined, kp) for kp in item["key_points"]]
    kp_retrieval = sum(kp_flags) / len(kp_flags) if kp_flags else 0.0

    bindings = item.get("bindings") or []
    bind_flags = [binding_hit(hits, b) for b in bindings]
    binding_rate = sum(bind_flags) / len(bind_flags) if bind_flags else None

    answer, kp_answer, must_not_hits = "", None, []
    if llm is not None:
        context = "\n\n".join(
            f"[{h['doc_name']} p.{h.get('page_no')} {h.get('section_title')}]\n{h['text']}"
            for h in hits
        )
        resp = await llm.chat([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"【资料】\n{context}\n\n【问题】\n{item['question']}"},
        ])
        answer = (resp.content or "").strip()
        flags = [match_key_point(answer, kp) for kp in item["key_points"]]
        kp_answer = sum(flags) / len(flags) if flags else 0.0
        must_not_hits = find_must_not(answer, item.get("must_not") or [])

    return {
        "id": item["id"],
        "type": item["type"],
        "question": item["question"],
        "recall_hit": recall_hit,
        "kp_retrieval": round(kp_retrieval, 3),
        "binding_rate": None if binding_rate is None else round(binding_rate, 3),
        "kp_answer": None if kp_answer is None else round(kp_answer, 3),
        "must_not_hits": must_not_hits,
        "answer": answer,
        "top": [
            {"doc": h["doc_id"], "page": h.get("page_no"),
             "section": h.get("section_title"), "score": round(h["score"], 3),
             "len": len(h["text"]), "markdown": "| --- |" in h["text"],
             "head": h["text"][:60].replace("\n", " ⏎ ")}
            for h in hits
        ],
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def mean(key: str) -> float | None:
        vals = [r[key] for r in rows if r[key] is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    return {
        "items": len(rows),
        "recall@5": round(sum(1 for r in rows if r["recall_hit"]) / len(rows), 3),
        "kp_retrieval": mean("kp_retrieval"),
        "binding_rate": mean("binding_rate"),
        "kp_answer": mean("kp_answer"),
        "hallucinated": sum(1 for r in rows if r["must_not_hits"]),
    }


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #

def render(arms: dict[str, dict[str, Any]], items: list[dict[str, Any]]) -> None:
    names = list(arms)

    print("\n## 逐题对比\n")
    header = "| 题 | 类型 |" + " | ".join(
        f"{n} 召回 / 关键点 / 行绑定 / 答案" for n in names
    ) + " |"
    print(header)
    print("|---|" + "---|" * (len(names) + 1))

    def fmt(v: Any) -> str:
        if v is None:
            return "—"
        if isinstance(v, bool):
            return "✓" if v else "✗"
        return f"{v:.2f}"

    for i, item in enumerate(items):
        cells = []
        for n in names:
            r = arms[n]["rows"][i]
            cells.append(
                f"{fmt(r['recall_hit'])}/{fmt(r['kp_retrieval'])}/"
                f"{fmt(r['binding_rate'])}/{fmt(r['kp_answer'])}"
            )
        print(f"| {item['id']} | {item['type']} | " + " | ".join(cells) + " |")

    print("\n## 汇总\n")
    print("| 口径 | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for key in ("recall@5", "kp_retrieval", "binding_rate", "kp_answer", "hallucinated"):
        print(f"| {key} | " + " | ".join(str(arms[n]["summary"][key]) for n in names) + " |")
    print("| chunk 数 | " + " | ".join(str(arms[n]["stats"]["chunks"]) for n in names) + " |")
    print("| 表格数 | " + " | ".join(str(arms[n]["stats"]["tables"]) for n in names) + " |")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true", help="只跑检索层，不花钱")
    ap.add_argument("--eval", nargs="+", default=[str(p) for p in EVALS],
                    help="评估集路径（可多个）")
    args = ap.parse_args()

    settings = get_settings()
    items: list[dict[str, Any]] = []
    for path in args.eval:
        p = Path(path)
        items.extend(
            json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()
        )

    embedder = Embedder.from_settings(settings)
    llm = None if args.no_llm else OpenAILLMClient.from_settings(settings)

    report: dict[str, Any] = {
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "evals": [str(Path(p)) for p in args.eval],
        "items": [{"id": i["id"], "type": i["type"], "question": i["question"]} for i in items],
        "arms": {},
    }

    for name, table_mode, hybrid in ARMS:
        t0 = time.perf_counter()
        retriever, stats = await build_retriever(embedder, table_mode, hybrid)
        rows = [await evaluate_item(it, retriever, llm) for it in items]
        report["arms"][name] = {
            "table_mode": table_mode,
            "hybrid": hybrid,
            "stats": stats,
            "rows": rows,
            "summary": summarize(rows),
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
        print(f"[{name}] {stats['chunks']} chunks → {report['arms'][name]['summary']}")

    if llm is not None:
        await llm.aclose()

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"table_ab_{time.strftime('%Y%m%d-%H%M')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    render(report["arms"], report["items"])
    print(f"\n写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
