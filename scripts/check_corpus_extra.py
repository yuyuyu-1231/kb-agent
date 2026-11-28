"""scripts/check_corpus_extra.py — 体检 data/corpus_extra 下新增的 PDF。

做什么：
    用和入库完全相同的 parse_pdf（chunk_size / overlap 取自 .env），
    对每份 PDF 统计字符数、chunk 数、页数，给出"能不能用"的判断。

判断标准：
    - 字符数 < 300            → 扫描件 / 无文字层，parse_pdf 抽不出东西
    - 页数 < 3                → 太短，切不出几个 chunk
    - 页数 > 100              → 太大，跑一轮评估要十几分钟（提示但仍列出）
    - 其余                    → 可用

为什么不直接调 ingest：
    ingest 会真的写 Qdrant。体检阶段只想"看数"，不应该有副作用。

用法：
    python scripts/check_corpus_extra.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from app.core.config import get_settings  # noqa: E402
from app.services.ingest import parse_pdf  # noqa: E402

# 现有语料的基准（用于算"扩到多少"）
BASELINE_DOCS = 4
BASELINE_CHUNKS = 54


async def main() -> int:
    s = get_settings()
    data_dir = Path(s.data_dir)
    extra = data_dir / "corpus_extra"

    print("=" * 74)
    print("corpus_extra 体检")
    print("=" * 74)
    print(f"  目录: {extra}")
    print(f"  分块参数: chunk_size={s.chunk_size}  overlap={s.chunk_overlap}")

    if not extra.exists():
        print("\n  ✗ 目录不存在")
        return 1

    pdfs = sorted(extra.glob("*.pdf"))
    others = [p for p in extra.iterdir() if p.is_file() and p.suffix.lower() != ".pdf"]
    if not pdfs:
        print(f"\n  ✗ 没有 PDF（目录里其他文件 {len(others)} 个）")
        for p in others:
            print(f"      {p.name}")
        print("\n  注意：parse_pdf 只读 PDF。Word / TXT 需要先转成 PDF。")
        return 1

    print(f"\n  找到 {len(pdfs)} 份 PDF\n")

    ok: list[tuple[str, int, int, int]] = []   # (name, chunks, chars, pages)
    bad: list[tuple[str, str]] = []

    for pdf in pdfs:
        size_kb = pdf.stat().st_size / 1024
        try:
            chunks, _parsed = await asyncio.to_thread(
                parse_pdf, pdf, chunk_size=s.chunk_size, overlap=s.chunk_overlap
            )
        except Exception as exc:  # noqa: BLE001
            bad.append((pdf.name, f"解析失败 {type(exc).__name__}"))
            print(f"  ✗ {pdf.name:<38} {size_kb:>7.1f}KB   解析失败")
            continue

        if not chunks:
            bad.append((pdf.name, "抽不出文本（扫描件？）"))
            print(f"  ✗ {pdf.name:<38} {size_kb:>7.1f}KB   抽不出文本")
            continue

        chars = sum(len(c.get("text", "")) for c in chunks)
        pages = max((c.get("page_no") or 0) for c in chunks)

        if chars < 300:
            bad.append((pdf.name, f"仅 {chars} 字（扫描件？）"))
            print(f"  ✗ {pdf.name:<38} {size_kb:>7.1f}KB   {chars:>6} 字   太短")
            continue

        flag = ""
        if pages < 3:
            flag = "  ⚠ 页数偏少"
        elif pages > 100:
            flag = "  ⚠ 页数偏多，跑评估会慢"

        ok.append((pdf.name, len(chunks), chars, pages))
        print(
            f"  ✓ {pdf.name:<38} {size_kb:>7.1f}KB   "
            f"{pages:>3} 页  {chars:>7} 字  {len(chunks):>3} chunks{flag}"
        )

    # ---------------------------------------------------------------- 汇总
    print("\n" + "=" * 74)
    print("汇总")
    print("=" * 74)
    new_chunks = sum(c for _, c, _, _ in ok)
    print(f"  可用：{len(ok)} 份   不可用：{len(bad)} 份")
    print(f"  新增 chunk：{new_chunks}")
    print(f"  现有语料：{BASELINE_DOCS} 份 / {BASELINE_CHUNKS} chunks")
    print(f"  合计：{BASELINE_DOCS + len(ok)} 份 / {BASELINE_CHUNKS + new_chunks} chunks")

    total = BASELINE_CHUNKS + new_chunks
    print()
    if total < 100:
        print("  → 还是偏小，Recall 大概率仍在 95% 以上，说服力有限")
    elif total < 200:
        print("  → 勉强够，Recall 预计 92-94%")
    elif total < 400:
        print("  → 合适，Recall 预计 88-92%，这个数字经得起追问")
    else:
        print(f"  → 偏大（{total} chunks），一轮评估 8-15 分钟，但数据最有说服力")

    if bad:
        print("\n  不可用清单：")
        for name, why in bad:
            print(f"    {name}  ← {why}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
