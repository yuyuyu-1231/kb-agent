r"""探测 pdfplumber 能否识别出 PDF 里的表格（改代码前的准入检查）。

为什么先探测再改代码：
表格识别的成败取决于 PDF 里**有没有可用的矢量线/文本对齐**。如果这份 PDF
的框线被导出成图片、或者线条不闭合，pdfplumber 返回空列表——那种情况下
"表格结构化"根本无从谈起，继续改 ingest.py 只是白写。

所以这个脚本先回答一个问题：pdfplumber 能不能给出二维数组？
能，才动 ingest.py；不能，就停下来换方案（OCR / Word 原件解析）。

顺带打印 pymupdf 的 blocks，直观看到"当前 parse_pdf 拿到的是什么"——
表格每行会被拆成几个块、行与行之间会不会被 merge_broken_lines 拼成一坨。

跑法：
    python scripts/probe_tables.py                     # 默认探新语料
    python scripts/probe_tables.py <pdf路径>
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pdfplumber  # noqa: E402
import pymupdf  # noqa: E402

DEFAULT_PDF = ROOT / "data" / "corpus" / "差旅住宿标准对照表.pdf"


def probe(path: Path) -> int:
    print(f"# 文件：{path.name}  ({path.stat().st_size / 1024:.1f} KB)")

    total_tables = 0
    with pdfplumber.open(str(path)) as pdf:
        print(f"# 页数：{len(pdf.pages)}")
        for page_idx, page in enumerate(pdf.pages, start=1):
            found_tables = page.find_tables()
            print(f"\n=== p.{page_idx}  识别到 {len(found_tables)} 张表 "
                  f"（page 尺寸 {page.width:.0f}x{page.height:.0f}）===")
            for t_idx, found in enumerate(found_tables, start=1):
                table = found.extract()
                rows = len(table)
                cols = max((len(r) for r in table), default=0)
                print(f"\n-- 表 {t_idx}：{rows} 行 x {cols} 列 --")
                for r in table:
                    print("   ", r)

                # 体检：区分“合并单元格占位”与“格子真的空着”。
                # 前者在 pdfplumber 里是 rows[r].cells[c] is None，是“被别的格吃掉了”；
                # 后者是格子在、但没文字。两者处理方式完全不同（见 _fill_merged_cells）。
                blanks = sum(1 for r in table for c in r if c is None or str(c).strip() == "")
                spanned = (
                    sum(1 for row in found.rows for c in row.cells if c is None)
                    if len(found.rows) == len(table) else -1
                )
                extra = f"（其中纵向/横向合并占位 {spanned} 个）" if spanned >= 0 else ""
                print(f"   [体检] 空单元格 {blanks} 个{extra}")
                print(f"   [bbox] 表定位 {tuple(round(v, 1) for v in found.bbox)}")
            total_tables += len(found_tables)

    print(f"\n# 合计识别到 {total_tables} 张表")

    # ---- 对比：当前 parse_pdf 用的 pymupdf blocks 长什么样 ----
    doc = pymupdf.open(str(path))
    try:
        for page_idx in range(doc.page_count):
            blocks = [b for b in doc[page_idx].get_text("blocks") if b[6] == 0]
            texts = [str(b[4]).strip().replace("\n", "⏎") for b in blocks if str(b[4]).strip()]
            if not any(len(t) < 60 for t in texts):
                continue
            print(f"\n=== pymupdf 视角 p.{page_idx + 1}：{len(texts)} 个文本块 ===")
            for b in blocks:
                raw = str(b[4]).strip()
                if not raw:
                    continue
                print(f"   y=[{b[1]:.0f},{b[3]:.0f}] x0={b[0]:.0f} | {raw[:70]!r}")
    finally:
        doc.close()
    return 0 if total_tables else 1


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PDF
    raise SystemExit(probe(target))
