"""app/services/ingest.py — PDF 摄入：解析 -> 清洗 -> 分块。

这是全链路里最"脏"的一段，因为 PDF 没有语义结构，只有坐标。
下面每一步都是被真实数据逼出来的，不是设计出来的：

1. **页眉页脚必须剔除**
   每页都有的"公司名 + 文档名"和"- 第 N 页 -"，会进入每个 chunk。
   后果有两个：一是污染检索（任何 query 都可能匹配到页眉的字），
   二是浪费 token。

   检测不能只看 y 坐标。实测发现：各页的章节标题也在同一个 y 位置
   （因为版式固定），只看位置会把标题误删。所以必须
   **位置在上下 10% 区域 + 去掉数字后内容高度重复**，两个条件同时满足。

2. **被切碎的行必须合并回去**
   pymupdf 的 get_text("blocks") 在行距偏大时会把一段话切成多个 block：
       y=[166.5,179.1] 本手册适用于与公司签订劳动合同的全体员工……另有约定的从
       y=[182.3,194.9] 其约定。
   不合并的话，chunk 会是半句话，检索和生成都会受影响。

   合并规则：同一页 + x0 接近 + 行间距小 + 上一块不是句末标点。
   拼接时中文之间不加空格（否则会出现"其约定 。"这种），
   只有两边都是 ASCII 字母数字时才加空格。

3. **章节标题要跟着 chunk 走**
   chunk 的 payload 里有 section_title，第 4 周做"标题感知分块"、
   以及答案里说"依据第三章 3.2 节"都要用它。
   v1 只做"遇到标题就强制开新 chunk"，不做更复杂的标题层级树。

4. **块内不打断语义**
   分块按"完整段落"聚合，不按字符硬切。宁可某个 chunk 略超 chunk_size，
   也不要把一句话从中间切开 —— 后者会让 embedding 语义偏移。

5. **表格必须单独走一遍 pdfplumber**
   pymupdf 的 blocks 会把整张表压成一个块，单元格按阅读顺序竖着排：

       y=[167,486] 职级 ⏎ 城市级别 ⏎ 住宿标准 ⏎ P4 ⏎ 一线 ⏎ 500 ⏎ P4 ⏎ 二线 ⏎ ...

   "一行 = 一个职级的一条标准"这个结构彻底消失，再经 merge_broken_lines
   拼接，最后是一行几百字的流水账，既读不懂也没法做跨行对比。
   所以表格不交给 pymupdf：pdfplumber 单独提取二维数组 -> 转 markdown，
   然后把原块流里"落在表格区域内"的文本块丢掉，用 markdown 块顶上去。
   前 4 步的块模式完全保留（页眉页脚剔除靠它）。
"""

from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pymupdf

# 章节标题：第一章 / 第 1 章 / 一、
CHAPTER_RE = re.compile(r"^第\s*[一二三四五六七八九十百零\d]+\s*章")
# 小节标题：1.1 / 3.2.1
SECTION_RE = re.compile(r"^\d+\.\d+(\s|$)")
# 句子结束标点，用来判断"这块结束了吗"
SENTENCE_END = ("。", "！", "？", "；", "：", ".", "!", "?", ";", ":")
# 目录行：章节名后面跟一串点号再跟页码，例如 "第三章  假期制度 ........ 4"
# 这种行也以 "第X章" 开头，不排除的话会被误判成真标题。
DOT_LEADER_RE = re.compile(r"[.．·]{3,}")


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #

@dataclass
class Block:
    """一个文本块。坐标来自 PDF，doc_offset 是它全文里的字符位置。"""
    page_no: int
    x0: float
    y0: float
    y1: float
    text: str
    section_title: str = ""
    is_heading: bool = False
    doc_offset: int = 0
    # x1 只在"判断某个文本块是否落在表格区域内"时用到（见 inject_tables）。
    # 放在最后并给默认值：测试里 blk() 按位置构造 Block，加在中间会错位。
    x1: float = 0.0
    # 表格块：text 是 markdown。分块时它自成一块，不参与 overlap 与合并。
    is_table: bool = False

    def __post_init__(self) -> None:
        self.text = self.text.strip()


@dataclass
class IngestResult:
    doc_id: str
    doc_name: str
    pages: int
    blocks: int
    chunks: int
    dropped_margin_blocks: int
    sections: list[str] = field(default_factory=list)
    # 识别出的表格张数（pdfplumber）。0 表示这份文档没表格或走了 table_mode="off"。
    tables: int = 0
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "doc_name": self.doc_name,
            "pages": self.pages,
            "blocks": self.blocks,
            "chunks": self.chunks,
            "dropped_margin_blocks": self.dropped_margin_blocks,
            "sections": self.sections,
            "tables": self.tables,
            "elapsed_ms": self.elapsed_ms,
        }


# --------------------------------------------------------------------------- #
# 第 1 步：提取
# --------------------------------------------------------------------------- #

def extract_blocks(pdf_path: Path) -> tuple[list[Block], int, float]:
    """逐页提取文本块。返回 (blocks, 页数, 页高)。

    用 get_text("blocks") 而不是 get_text("text")：
    - text 模式把整页拼成一个字符串，页码/页眉混在正文里没法剔除
    - blocks 模式保留每个块的坐标，才有机会按位置过滤
    """
    doc = pymupdf.open(str(pdf_path))
    try:
        page_count = doc.page_count
        page_height = doc[0].rect.height if page_count else 842.0

        blocks: list[Block] = []
        offset = 0
        for page_idx in range(page_count):
            page = doc[page_idx]
            for raw in page.get_text("blocks"):
                x0, y0, x1, y1, text, _block_no, block_type = raw
                if block_type != 0:      # 0 = 文本块，1 = 图片
                    continue
                block = Block(
                    page_no=page_idx + 1,
                    x0=float(x0),
                    y0=float(y0),
                    y1=float(y1),
                    text=str(text),
                    doc_offset=offset,
                    x1=float(x1),
                )
                if not block.text:
                    continue
                blocks.append(block)
                offset += len(block.text)
        return blocks, page_count, float(page_height)
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# 第 1.5 步：表格结构化（pdfplumber 单独走一遍）
# --------------------------------------------------------------------------- #

# 单元格里的换行会打断 markdown 的行结构（"| a\nb |" 不再是合法行）；
# 竖线会被当成列分隔符。两个都必须压掉，否则生成的 markdown 自己都解析不回去。
_CELL_NEWLINE_RE = re.compile(r"\s*\n\s*")
PIPE_PLACEHOLDER = "丨"


def _cell_text(value: Any) -> str:
    """单元格清洗：None -> 空串，内部换行 -> 空格，竖线 -> 全角替代。"""
    if value is None:
        return ""
    text = _CELL_NEWLINE_RE.sub(" ", str(value))
    return text.replace("|", PIPE_PLACEHOLDER).strip()


def _fill_merged_cells(
    rows: list[list[str]], spanned: list[list[bool]]
) -> list[list[str]]:
    """把纵向合并的单元格向下填充。

    为什么必须做：Word 里“职级”一列常常是 3 行合一个格，pdfplumber 对被合并
    的格返回 None。不填的话 markdown 里就是：

        | P5 | 一线 | 100 | 300 | … |
        |    | 二线 |     | 250 | … |

    “二线那行的通讯补贴是多少”直接从块里消失了——旧方案丢的正是这层信息，
    而且丢得静默无声。填充后每一行都能单独读懂。

    为什么用 spanned 而不是“值为空就填”：空串可能是“这格真的没内容”，
    盲目向下填会把上一行的备注复制到下一行，凭空造数据。
    `page.find_tables()[i].rows[r].cells[c] is None` 是 pdfplumber 给出的
    “该格被其他格吃掉了”信号，只有它才能区分“合并”和“真空”。

    已知边界：只做纵向。横向合并（跨列）的格子不展开，markdown 里留空。
    """
    if not spanned or not any(any(r) for r in spanned):
        return rows

    out: list[list[str]] = []
    for r, row in enumerate(rows):
        new_row = list(row)
        for c, value in enumerate(new_row):
            if r == 0 or not spanned[r][c]:
                continue
            rr = r - 1
            while rr >= 0 and spanned[rr][c]:
                rr -= 1
            new_row[c] = out[rr][c] if rr >= 0 else value
        out.append(new_row)
    return out


def rows_to_markdown(rows: list[list[Any]]) -> str:
    """二维数组 -> markdown 表格。第一行当表头。

    列数对齐不能省：Word 的合并单元格（横向合并）会让某几行少列，
    markdown 行宽不齐会导致模型读出的列含义错位。
    """
    cleaned = [[_cell_text(c) for c in row] for row in rows]
    cols = max((len(r) for r in cleaned), default=0)
    if cols == 0:
        return ""
    cleaned = [r + [""] * (cols - len(r)) for r in cleaned]

    header, body = cleaned[0], cleaned[1:]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in body)
    return "\n".join(lines)


def extract_tables(
    pdf_path: Path,
    *,
    min_rows: int = 2,
    min_cols: int = 2,
) -> list[Block]:
    """用 pdfplumber 提表格，返回 is_table=True 的 Block（text 是 markdown）。

    为什么不用 pymupdf 自带的 find_tables：pdfplumber 默认的 lines 策略
    直接吃矢量框线，对“Word 导出的制度文档”几乎零误判；而这条链路上
    **误报比漏报贵**——误报会把正常段落换成 markdown，反而破坏原有分块
    （而原分块是剔页眉页脚和段落合并的基础，不能动）。

    min_rows/min_cols 是降噪阀值：2x1 和 1xN 的“表格”实际上是分栏正文，
    当成表格处理会把段落拆碎。
    """
    import pdfplumber          # 延迟 import：不是每条链路都要提表格（比如单测）

    tables: list[Block] = []
    prev_header: list[str] | None = None
    prev_page = 0
    prev_bottom = 0.0
    prev_page_h = 0.0

    with pdfplumber.open(str(pdf_path)) as pdf:
        for page_idx, page in enumerate(pdf.pages, start=1):
            page_h = float(page.height)

            for found in page.find_tables():
                extracted = found.extract()
                if not extracted:
                    continue
                ncols = max(len(r) for r in extracted)

                # spanned[r][c] = 这格被合并掉了。拿不到行结构时退化为不填充（宁可漏填，
                # 也不要错填）——行数对不上说明 pdfplumber 的内部行和 extract 结果不同构。
                if len(found.rows) == len(extracted):
                    spanned: list[list[bool]] = []
                    for r_idx, row in enumerate(found.rows):
                        flags = [cell is None for cell in row.cells]
                        flags += [False] * max(0, len(extracted[r_idx]) - len(flags))
                        spanned.append(flags[: max(ncols, len(flags))])
                else:
                    spanned = [[False] * ncols for _ in extracted]

                rows = [[_cell_text(c) for c in row] for row in extracted]
                rows = _fill_merged_cells(rows, spanned)
                rows = [r for r in rows if any(cell for cell in r)]   # 去全空行
                if len(rows) < min_rows or max(len(r) for r in rows) < min_cols:
                    continue

                x0, top, x1, bottom = (float(v) for v in found.bbox)
                header, body = rows[0], rows[1:]

                # 跨页续表：上一张表顶到页底 + 本表首行不是它的表头 -> 复用上一张表头。
                # 不处理的话，第二页那片 markdown 会“没有表头”，列含义直接丢失。
                if (
                    prev_header is not None
                    and page_idx == prev_page + 1
                    and prev_bottom >= prev_page_h * 0.85
                    and header != prev_header
                ):
                    header, body = prev_header, rows

                tables.append(
                    Block(
                        page_no=page_idx,
                        x0=x0,
                        y0=top,
                        y1=bottom,
                        x1=x1,
                        text=rows_to_markdown([header, *body]),
                        is_table=True,
                    )
                )
                prev_header, prev_page = header, page_idx
                prev_bottom, prev_page_h = bottom, page_h

    return tables


def _inside_table(block: Block, table: Block) -> bool:
    """block 是否落在表格区域内（按面积重叠比例判）。

    不用“中心点在框内”：Word 会把单元格 padding 算进文本块，块边界
    往往比表格 bbox 大一圈，中心点法会漏判。实测上表的重叠比在 0.8 左右，
    阀值 0.5 很安全。
    """
    if block.x1 <= 0:
        return False
    ix = min(block.x1, table.x1) - max(block.x0, table.x0)
    iy = min(block.y1, table.y1) - max(block.y0, table.y0)
    if ix <= 0 or iy <= 0:
        return False
    area = max((block.x1 - block.x0) * (block.y1 - block.y0), 1e-6)
    return (ix * iy) / area >= 0.5


def _table_cells(markdown: str) -> set[str]:
    """从 markdown 反推所有单元格文本，用来判断“这一行是不是表格内容”。"""
    cells: set[str] = set()
    for line in markdown.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        for part in line.strip("|").split("|"):
            part = part.strip()
            if part and set(part) - {"-", " "}:
                cells.add(part)
    return cells


def _strip_table_lines(text: str, cells: set[str]) -> tuple[str, bool]:
    """去掉块里属于表格的行，保留被 pymupdf 粘进来的正文。

    为什么不能“整块丢掉”：表格底边紧跟着一行小标题时，pymupdf 会把两者
    并成同一个 block（实测 p4 的“2.3  超标与特例”就这样被粘进表格块），
    整块丢掉会**静默丢正文**，而且不报错、不警告。

    判据：整行等于某个单元格，或整行拆开后每一个 token 都是单元格内容
    （宽表会被 pymupdf 压成 "P4 一线 500" 这种一行）。两条都不满足的
    行就是真正文，必须保留。

    返回值第二个元素是“保留行是否全在表格行之后”：块只给了整体 bbox，
    丢掉表格后必须重新定位——表下的小标题如果还沿用原 y0（表格上边界），
    它会被当成表的标题（section_title 错位），排到表前面。
    """
    kept: list[tuple[int, str]] = []
    first_table_line = -1
    for idx, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        tokens = stripped.split()
        if stripped in cells or all(t in cells for t in tokens):
            if first_table_line < 0:
                first_table_line = idx
            continue
        kept.append((idx, stripped))

    body = "\n".join(line for _, line in kept)
    below_only = bool(kept) and (first_table_line < 0 or kept[0][0] > first_table_line)
    return body, below_only


def inject_tables(blocks: list[Block], tables: list[Block]) -> list[Block]:
    """把表格 markdown 块按 y 坐标插回原块流，并丢掉表格区域内的文本块。

    不丢的话表格会进两次：一次是压平后的流水账，一次是 markdown。
    两份共存不仅浪费 token，还会让检索同时命中“有结构”和“没结构”两个版本。

    实现上分两步（不能一步做完）：
    1. 先扫一遍，把表格区域内的文本块全部丢掉；
    2. 再把表格块按“第一个整体位于表格下方的块”为锚点插入。

    为什么不能边扫边插：块流里页眉/页脚的 y 坐标是乱的（页脚 y=793
    比表格 y=472 大），按“扫到一个更靠下的块就插”会把表插到页首。

    tables 为空时原样返回（无表格文档的分块结果完全不变）。
    """
    if not tables:
        return blocks

    by_page: dict[int, list[Block]] = defaultdict(list)
    for t in tables:
        by_page[t.page_no].append(t)

    # 有表格的页先按 (y, x) 归一化阅读顺序。
    # pymupdf 返回的块序里页眉在最前、页脚紧跟在后面（y=793），
    # 不归一化就找不到“表格下方的锚点”——实测表会被插到页首。
    # 无表格的页保持原序，保证旧语料的块序完全不变。
    grouped: dict[int, list[Block]] = defaultdict(list)
    for b in blocks:
        grouped[b.page_no].append(b)
    ordered: list[Block] = []
    for page_no in sorted(grouped):
        page_blocks = grouped[page_no]
        if page_no in by_page:
            page_blocks = sorted(page_blocks, key=lambda b: (b.y0, b.x0))
        ordered.extend(page_blocks)

    # 第 1 步：丢掉表格区域内的文本块
    # （不能整块丢：粘在表底边上的正文行要按行挑回来，见 _strip_table_lines）
    out: list[Block] = []
    for b in ordered:
        page_tables = by_page.get(b.page_no) or []
        host = next((t for t in page_tables if _inside_table(b, t)), None)
        if host is None:
            out.append(b)
            continue
        rest, below_only = _strip_table_lines(b.text, _table_cells(host.text))
        if not rest:
            continue                    # 整块都是表格内容
        # 粘在表底边的小标题要重新定位到表格下方，否则它会排到表前面，
        # 让表继承了错误的 section_title（实测 2.2 的表格拿到了 2.3 的标题）
        y0 = host.y1 + 1.0 if below_only else b.y0
        out.append(
            Block(
                page_no=b.page_no,
                x0=b.x0,
                y0=y0,
                y1=b.y1,
                x1=b.x1,
                text=rest,
                section_title=b.section_title,
                doc_offset=b.doc_offset,
            )
        )

    # 第 2 步：把表插到正确位置（按页内 y 序）
    for page_no in sorted(by_page):
        for table in sorted(by_page[page_no], key=lambda t: t.y0):
            pos = next(
                (
                    i for i, x in enumerate(out)
                    if x.page_no == page_no and x.y0 > table.y1
                ),
                None,
            )
            if pos is None:
                # 表在页底：挂到该页最后一块之后
                last = max(
                    (i for i, x in enumerate(out) if x.page_no == page_no),
                    default=None,
                )
                pos = len(out) if last is None else last + 1
            out.insert(pos, table)

    # 表格 text 是 markdown，长度和 PDF 原文对不上，原来的 doc_offset 会错位；
    # 重排一遭保证单调（char_start/char_end 只要求单调，不要求等于 PDF 偏移）。
    offset = 0
    for b in out:
        b.doc_offset = offset
        offset += len(b.text)
    return out


def _row_sentence(header: list[str], row: list[str]) -> str:
    """把一行写成一条记录句：'职级 P6，城市级别为一线，住宿标准为 780。'

    为什么要多写这一句（而 chunk 里已经有 markdown 表了）：
    bi-encoder 对竖线表格极不友好。实测同一张 24 行表，纯 markdown 与
    query 的余弦 0.53，写成逐行白话后 0.73（消融数据见 docs/TABLES.md）。
    竖线和 "---" 占了大量 token 却不携带任何语义。

    所以表格块采用**双表示**：白话行负责被召回，markdown 负责给模型看
    精确的行列对齐。两者内容一样，但服务的对象不同。
    """
    if not row:
        return ""
    head = f"{header[0]} {row[0]}" if header and header[0] else row[0]
    rest = [
        f"{header[i]}为{row[i]}"
        for i in range(1, min(len(header), len(row)))
        if row[i]
    ]
    return head + "，" + "，".join(rest) + "。" if rest else head + "。"


def _markdown_rows(text: str) -> tuple[list[str], list[list[str]]]:
    """从 markdown 还原 (表头, 数据行)。单元格里的 | 已换成 丨，不会歧义。"""
    header: list[str] = []
    body: list[list[str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(set(c) <= {"-", " "} for c in cells):
            continue                      # 分隔行
        if not header:
            header = cells
        else:
            body.append(cells)
    return header, body


def _column_summary(
    header: list[str], body: list[list[str]], max_enum: int = 12
) -> str:
    """列摘要：列名 + （去重取值）。取值超过 max_enum 就不枚举。

    为什么要这一行：bge 这类 bi-encoder 对 markdown 表格很不友好。
    实测同一张表：纯 markdown 与 query 的余弦只有 0.53，而把列名和取值
    写成一句话后能到 0.61（消融数据见 docs/TABLES.md）。
    原因是竖线和 "---" 都是噪声 token，而 query 里的 "P6""一线" 反而
    碰不到——列摘要把这两类词显式地摆到同一个句子里。

    不枚举过长的列：24 行的金额列枚举出来是 100 个字符的噪声，
    query 里几乎不会出现具体金额，反而稀释 embedding。
    """
    parts: list[str] = []
    for idx, name in enumerate(header):
        values: list[str] = []
        for row in body:
            if idx < len(row) and row[idx] and row[idx] not in values:
                values.append(row[idx])
        if 1 < len(values) <= max_enum:
            parts.append(f"{name}（{'、'.join(values)}）")
        else:
            parts.append(name)
    return "列：" + "｜".join(parts)


def expand_tables(
    blocks: list[Block], limit: int, rows_per_part: int = 6
) -> list[Block]:
    """给表格块加“表序号 + 列摘要 + 逐行白话”，再按行切片。

    三个动作合在一起，是因为它们解决同一个问题：让表格块既**能被召回**
    又**保留结构**。

    1. **逐行白话**：把每行写成一句话，补上竖线表格对 bi-encoder 的天然
       劣势（消融数据：0.53 -> 0.73）；
    2. **列摘要**：列出列名与取值范围，query 里的 "P6""一线" 才碰得到；
    3. **切片**：24 行表约 500 字符，已越过 bge-small 的 512 token 窗口，
       尾部会被静默截断。按 rows_per_part 切片，每片重复表头、摘要与
       白话行，单独拿出来能读懂，也能直接做跨行对比。
    """
    out: list[Block] = []
    for b in blocks:
        if not b.is_table:
            out.append(b)
            continue

        header, body = _markdown_rows(b.text)
        if not header or not body:
            out.append(b)
            continue

        budget = max(limit - 90, 120)
        parts: list[list[list[str]]] = []
        cur: list[list[str]] = []
        cur_len = 0
        for row in body:
            md_row = "| " + " | ".join(row) + " |"
            cost = len(md_row) + len(_row_sentence(header, row)) + 2
            if cur and (len(cur) >= rows_per_part or cur_len + cost > budget):
                parts.append(cur)
                cur, cur_len = [], 0
            cur.append(row)
            cur_len += cost
        if cur:
            parts.append(cur)

        for idx, part in enumerate(parts, start=1):
            if len(parts) == 1:
                caption = f"表 · {len(part)} 行"
            else:
                caption = (
                    f"表 {idx}/{len(parts)} · 本段 {len(part)} 行"
                    f"（全表 {len(body)} 行，表头与摘要每段重复）"
                )
            text = "\n".join([
                caption,
                _column_summary(header, part),
                *[_row_sentence(header, row) for row in part],
                rows_to_markdown([header, *part]),
            ])
            out.append(
                Block(
                    page_no=b.page_no,
                    x0=b.x0,
                    y0=b.y0,
                    y1=b.y1,
                    x1=b.x1,
                    text=text,
                    section_title=b.section_title,
                    doc_offset=b.doc_offset,
                    is_table=True,
                )
            )
    return out


# --------------------------------------------------------------------------- #
# 第 2 步：剔除页眉页脚
# --------------------------------------------------------------------------- #

def _normalize_for_compare(text: str) -> str:
    """把数字替换掉，用来比较"是不是同一行模板"。

    "- 第 3 页 / 共 6 页 -" 和 "- 第 4 页 / 共 6 页 -" 归一化后相同，
    而"第三章 假期制度"和"第五章 费用报销"归一化后仍不同。
    """
    return re.sub(r"\d+", "#", text.strip())


def detect_margin_keys(
    blocks: list[Block],
    page_height: float,
    *,
    band_ratio: float = 0.10,
    page_ratio: float = 0.80,
) -> set[int]:
    """找出页眉页脚所在的 y 位置（按 5pt 粒度取整）。

    两个条件同时满足才判定：
    1. 位置落在页面上下 band_ratio 区域内（默认各 10%）
    2. 该位置上的文本，去掉数字后，在 page_ratio 以上的页里重复出现

    只用条件 1 会误杀固定的章节标题（实测踩过）；只用条件 2 会误杀
    每页重复出现的正文模板。两个一起才稳。
    """
    if not blocks:
        return set()

    page_numbers = {b.page_no for b in blocks}
    total_pages = len(page_numbers)
    if total_pages < 3:
        # 页数太少，"重复出现"没有统计意义
        return set()

    top_limit = page_height * band_ratio
    bottom_limit = page_height * (1.0 - band_ratio)

    candidates: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for b in blocks:
        # 表格块不参与页眉页脚统计：它的 y0 是表格上边界，不是“版面装饰”，
        # 而且 markdown 内容本来也不可能“逐页重复”。
        if b.is_table:
            continue
        in_top = b.y0 < top_limit
        in_bottom = b.y1 > bottom_limit
        if not (in_top or in_bottom):
            continue
        key = int(round(b.y0 / 5.0) * 5)
        candidates[key].append((b.page_no, b.text))

    bad: set[int] = set()
    for key, items in candidates.items():
        pages_hit = len({p for p, _ in items})
        if pages_hit < total_pages * page_ratio:
            continue
        normalized = [_normalize_for_compare(t) for _, t in items]
        most_common_count = Counter(normalized).most_common(1)[0][1]
        if most_common_count >= pages_hit * page_ratio:
            bad.add(key)

    return bad


def drop_margins(blocks: list[Block], bad_keys: set[int]) -> tuple[list[Block], int]:
    """剔除页眉页脚块，返回 (保留的块, 剔除数量)。"""
    if not bad_keys:
        return blocks, 0
    kept: list[Block] = []
    dropped = 0
    for b in blocks:
        if b.is_table:
            kept.append(b)          # 表格永不按页边距剔除
            continue
        key = int(round(b.y0 / 5.0) * 5)
        if key in bad_keys:
            dropped += 1
            continue
        kept.append(b)
    return kept, dropped


# --------------------------------------------------------------------------- #
# 第 3 步：合并断行
# --------------------------------------------------------------------------- #

def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in "-_/")


def _join_text(left: str, right: str) -> str:
    """拼两段文字。

    中文换行处直接拼（PDF 里"其约定。"的"其"就是上一行的延续）；
    只有两边都是英文/数字时才补一个空格，否则 "work" + "flow" 会变成 "workflow"。
    """
    if not left:
        return right
    if not right:
        return left
    if _is_ascii_word(left[-1]) and _is_ascii_word(right[0]):
        return left + " " + right
    return left + right


def merge_broken_lines(blocks: list[Block], gap_tolerance: float = 8.0) -> list[Block]:
    """把被 PDF 切断的同一段合并回去。

    判定"是同一段"的四个条件：
    - 同一页
    - 左边界接近（版式一致，允许 6pt 误差）
    - 行间距小（y0 - 上块 y1 < gap_tolerance）
    - 上一块不是句末标点（否则是段落结束）
    """
    if not blocks:
        return []

    merged: list[Block] = [blocks[0]]
    for b in blocks[1:]:
        prev = merged[-1]
        same_page = b.page_no == prev.page_no
        aligned = abs(b.x0 - prev.x0) < 6.0
        close = (b.y0 - prev.y1) < gap_tolerance
        not_finished = not prev.text.endswith(SENTENCE_END)

        # 表格块两侧不合并：把 markdown 拼进流水账会同时毁掉表格和正文
        if prev.is_table or b.is_table:
            merged.append(b)
            continue

        if same_page and aligned and close and not_finished:
            prev.text = _join_text(prev.text, b.text)
            prev.y1 = b.y1
        else:
            merged.append(b)
    return merged


# --------------------------------------------------------------------------- #
# 第 4 步：识别章节
# --------------------------------------------------------------------------- #

def is_heading(text: str) -> bool:
    """判断一个块是不是标题。

    三个条件：短、匹配章节编号格式、且不是目录行。
    - 只按长度判断会把短段落误判成标题
    - 只按格式判断会让带编号的长句被当成标题
    - 不排除目录行的话，"第三章  假期制度 ...... 4" 会被当成第三章的开头，
      产出一堆只有 40 字的垃圾 chunk（实测踩过）
    """
    t = text.strip()
    if not t or len(t) > 40:
        return False
    if "\n" in t:
        return False
    if DOT_LEADER_RE.search(t):
        return False
    return bool(CHAPTER_RE.match(t) or SECTION_RE.match(t))


def assign_sections(blocks: list[Block]) -> list[str]:
    """给每个块打上所属章节，返回出现过的章节列表（按顺序）。"""
    current = ""
    seen: list[str] = []
    for b in blocks:
        if is_heading(b.text):
            b.is_heading = True
            current = b.text.strip()
            if current not in seen:
                seen.append(current)
        b.section_title = current
    return seen


# --------------------------------------------------------------------------- #
# 第 5 步：分块
# --------------------------------------------------------------------------- #

def chunk_blocks(
    blocks: list[Block],
    *,
    chunk_size: int = 400,
    overlap: int = 80,
) -> list[dict[str, Any]]:
    """把块聚合成 chunk。

    三个规则：
    1. 遇到标题强制开新 chunk（v1 的"标题感知"）
    2. 累积长度超过 chunk_size 就切
    3. 切的时候保留尾部 overlap 字符作为下一块的开头（上下文不丢）

    刻意不做的事：不从句子中间切。宁可某块超长，也不破坏语义完整性 ——
    因为 embedding 对半句话的编码质量明显更差。
    """
    if not blocks:
        return []

    chunks: list[dict[str, Any]] = []
    buf: list[Block] = []
    buf_len = 0

    def flush(carry_overlap: bool = True) -> None:
        nonlocal buf, buf_len
        if not buf:
            return
        # 逐块拼：表格块用自己的 markdown，段落块继续走 _join_text（中文不加空格）。
        # 表格前面补一行 "## 章节标题"：payload 里的 section_title 只给程序看，
        # 真正进 embedding 和模型上下文的是 text，标题不进 text 等于没带。
        parts: list[str] = []
        for b in buf:
            if b.is_table:
                head = f"## {b.section_title}\n" if b.section_title else ""
                parts.append(f"{head}{b.text}")
            elif parts:
                parts[-1] = _join_text(parts[-1], b.text)
            else:
                parts.append(b.text)
        text = "\n\n".join(parts)
        chunks.append({
            "text": text,
            "page_no": buf[0].page_no,
            # 取 buf 中最后一个块的章节：一个 chunk 里可能跨了标题，
            # 正文实际归属最近的那个标题
            "section_title": buf[-1].section_title,
            "chunk_index": len(chunks),
            "char_start": buf[0].doc_offset,
            "char_end": buf[-1].doc_offset + len(buf[-1].text),
        })

        if not carry_overlap or overlap <= 0:
            buf, buf_len = [], 0
            return

        # 保留尾部若干块做 overlap；标题块不参与重叠（它是新段落的起点）
        # 表格块也不参与：否则下一块会以半张表开头，表头和内容分家
        keep: list[Block] = []
        keep_len = 0
        for b in reversed(buf):
            if b.is_heading or b.is_table:
                break
            if keep_len + len(b.text) > overlap:
                break
            keep.insert(0, b)
            keep_len += len(b.text)
        buf, buf_len = keep, keep_len

    for b in blocks:
        # 换页强制切分：chunk 只有一个 page_no，跨页会让页码溯源失真。
        # 这里不保留 overlap —— 把上一页的尾巴带到下一页，页归属就说不清了。
        if buf and b.page_no != buf[-1].page_no:
            flush(carry_overlap=False)

        if b.is_table:
            # 表格自成一块，三条理由：
            # ① markdown 表格被正文或 overlap 拼接后不再是合法表格；
            # ② 表格自带表头 + 章节标题，不依赖上下文；
            # ③ 表格通常 300-800 字符，塞进 400 的 buffer 会把整块撑爆。
            if buf:
                flush(carry_overlap=False)
            buf.append(b)
            buf_len += len(b.text)
            flush(carry_overlap=False)
            continue

        if b.is_heading and buf:
            # 只有当缓冲区里已经有正文时才切分。
            # 如果缓冲区里全是标题（连续两个标题），让它们和后续正文待在一块，
            # 否则会产生"只有标题、没有内容"的碎片 chunk（实测出现过 7-9 字符的块）。
            if any(not x.is_heading for x in buf):
                # carry_overlap=False：标题是新一节的起点，不需要带上一节的尾巴。
                # 之前写成 flush() + 手动清空 buf，导致 overlap 算完立刻丢弃 ——
                # 8 次无用计算，而且真实文档上膨胀比恒为 1.000（overlap 参数空转），
                # 是跑 trace_chunking.py 逐轮追踪时才发现的。
                flush(carry_overlap=False)

        if buf and buf_len + len(b.text) > chunk_size:
            flush()

        buf.append(b)
        buf_len += len(b.text)

    flush()
    return chunks


# --------------------------------------------------------------------------- #
# 完整流程
# --------------------------------------------------------------------------- #

def parse_pdf(
    pdf_path: Path,
    *,
    chunk_size: int = 400,
    overlap: int = 80,
    table_mode: str = "markdown",
    table_max_chars: int | None = None,
) -> tuple[list[dict[str, Any]], IngestResult]:
    """解析 + 清洗 + 分块。不涉及 embedding 和入库。

    table_mode：
      - "markdown"（默认）：表格走 pdfplumber -> markdown，再合并进块流；
      - "off"：完全退回纯 pymupdf 块模式，用于 A/B 对照实验。

    两者只差“表格怎么处理”，普通段落的分块结果完全一致——
    这是对照组可信的前提；否则 A/B 测到的是“换了整条链”而不是“加了表格结构化”。

    table_max_chars：单张表一片 markdown 的长度上限，超过就按行切开并重复表头。
    缺省 = chunk_size + 100。为什么不是越大越好：3 列窄表切到 300 字符一片
    就能被召回，而 7 列宽表一片 900 字符时，bge-small 的 512 token 窗口
    已经装不下，尾部会被静默截断。实测数据见 docs/TABLES.md。
    """
    if table_mode not in ("markdown", "off"):
        raise ValueError(f"table_mode 只能是 markdown / off，收到 {table_mode!r}")

    pdf_path = Path(pdf_path)
    blocks, pages, page_height = extract_blocks(pdf_path)

    tables: list[Block] = []
    if table_mode != "off":
        tables = extract_tables(pdf_path)
        blocks = inject_tables(blocks, tables)

    bad_keys = detect_margin_keys(blocks, page_height)
    blocks, dropped = drop_margins(blocks, bad_keys)
    blocks = merge_broken_lines(blocks)
    sections = assign_sections(blocks)
    # 切表必须在 assign_sections 之后：切片要继承 section_title
    blocks = expand_tables(
        blocks,
        limit=table_max_chars if table_max_chars is not None else chunk_size + 100,
    )
    chunks = chunk_blocks(blocks, chunk_size=chunk_size, overlap=overlap)

    result = IngestResult(
        doc_id=pdf_path.stem,
        doc_name=pdf_path.name,
        pages=pages,
        blocks=len(blocks),
        chunks=len(chunks),
        dropped_margin_blocks=dropped,
        sections=sections,
        tables=len(tables),
    )
    return chunks, result


async def ingest_pdf(
    pdf_path: Path,
    *,
    embedder: Any,
    store: Any,
    chunk_size: int = 400,
    overlap: int = 80,
    doc_id: str | None = None,
    table_mode: str = "markdown",
) -> IngestResult:
    """完整摄入：解析 -> 嵌入 -> 入库。

    doc_id 默认用文件名（不含扩展名）。重新上传同一文档时，
    先按 doc_id 删除旧数据再写入，避免改名后残留。
    """
    import time

    started = time.perf_counter()
    pdf_path = Path(pdf_path)
    chunks, result = parse_pdf(
        pdf_path, chunk_size=chunk_size, overlap=overlap, table_mode=table_mode
    )

    if doc_id:
        result.doc_id = doc_id
    if not result.doc_id:
        result.doc_id = uuid.uuid4().hex[:12]

    if not chunks:
        result.elapsed_ms = int((time.perf_counter() - started) * 1000)
        return result

    await store.ensure_collection()
    # 先清旧数据：同一文档重复上传时不残留旧的 chunk
    await store.delete_document(result.doc_id)

    vectors = await embedder.embed_passages([c["text"] for c in chunks])
    await store.upsert_chunks(
        doc_id=result.doc_id,
        doc_name=result.doc_name,
        chunks=chunks,
        vectors=vectors,
    )

    result.elapsed_ms = int((time.perf_counter() - started) * 1000)
    return result
