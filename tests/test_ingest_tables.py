"""表格结构化（第 1.5 步）的单测。

覆盖三段独立的逻辑：
- 二维数组 -> markdown（含脏数据：None / 换行 / 竖线 / 列数不齐）
- inject_tables：丢掉压平文本块 + 把表插到正确位置
- expand_tables：大表按行切片并重复表头
- chunk_blocks：表格自成一块、带章节标题、不参与 overlap

最后一个集成测试用真实表格 PDF，只在文件存在时跑。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.ingest import (
    Block,
    _cell_text,
    _fill_merged_cells,
    _inside_table,
    chunk_blocks,
    expand_tables,
    inject_tables,
    parse_pdf,
    rows_to_markdown,
)

ROOT = Path(__file__).resolve().parents[1]
TABLE_PDF = ROOT / "data" / "corpus" / "差旅住宿标准对照表.pdf"
WIDE_PDF = ROOT / "data" / "corpus" / "员工补贴与福利标准表.pdf"


def blk(
    page: int, y0: float, y1: float, text: str,
    x0: float = 72.0, x1: float = 0.0, is_table: bool = False,
    section: str = "",
) -> Block:
    return Block(
        page_no=page, x0=x0, y0=y0, y1=y1, text=text,
        x1=x1, is_table=is_table, section_title=section,
    )


# --------------------------------------------------------------------------- #
# 单元格 / markdown
# --------------------------------------------------------------------------- #

def test_cell_text_normalizes() -> None:
    assert _cell_text(None) == "", "None 必须变成空串，否则 markdown 里会出现 'None'"
    assert _cell_text("  多行\n单元格  ") == "多行 单元格", "单元格内换行会打断 markdown 行结构"
    assert _cell_text("A|B") == "A丨B", "竖线会被当成列分隔符"


def test_rows_to_markdown_basic() -> None:
    md = rows_to_markdown(
        [["职级", "住宿标准"], ["P6", "780"], ["P8", "1200"]]
    )
    assert md.splitlines()[0] == "| 职级 | 住宿标准 |"
    assert md.splitlines()[1] == "| --- | --- |"
    assert "| P6 | 780 |" in md
    assert "| P8 | 1200 |" in md


def test_rows_to_markdown_pads_merged_rows() -> None:
    """横向合并单元格会让某几行少列，必须补齐。"""
    md = rows_to_markdown([["A", "B", "C"], ["1", "2", "3"], ["合并", "4"]])
    for line in md.splitlines():
        assert line.count("|") == 4, f"每行都必须是 3 列：{line}"
    assert md.splitlines()[-1] == "| 合并 | 4 |  |"


def test_rows_to_markdown_empty() -> None:
    assert rows_to_markdown([]) == ""


def test_fill_merged_cells_vertical() -> None:
    """纵向合并的格子要被上一行填满；未被合并的空格不能动。"""
    rows = [
        ["职级", "级别", "值"],
        ["P5", "一线", "100"],
        ["", "二线", "250"],
        ["", "其他", "200"],
    ]
    spanned = [
        [False, False, False],
        [False, False, False],
        [True, False, True],
        [True, False, True],
    ]
    out = _fill_merged_cells(rows, spanned)
    assert out[2] == ["P5", "二线", "100"]
    assert out[3] == ["P5", "其他", "100"]


def test_fill_merged_cells_keeps_real_empty() -> None:
    """空串可能是“这格真的没内容”，不能被当成合并凭空填上。"""
    rows = [["a", "b"], ["1", ""], ["2", "x"]]
    spanned = [[False, False] for _ in rows]
    assert _fill_merged_cells(rows, spanned) == rows


def test_fill_merged_cells_noop_without_spans() -> None:
    rows = [["a", "b"], ["1", "2"]]
    assert _fill_merged_cells(rows, [[False, False], [False, False]]) == rows


# --------------------------------------------------------------------------- #
# 表格区域判定
# --------------------------------------------------------------------------- #

def test_inside_table_by_area_overlap() -> None:
    table = blk(3, 168.0, 472.5, "| a |", x0=107.6, x1=487.6, is_table=True)
    # 压平后的文本块比表格 bbox 大一圈（padding 被算进去），仍应判为表内
    assert _inside_table(blk(3, 166.9, 485.7, "职级", x0=72.0, x1=445.4), table)
    # 表格下方的正文块不能被误吞
    assert not _inside_table(blk(3, 500.0, 512.0, "正文", x0=72.0, x1=400.0), table)
    # 没有 x1 的块（测试构造）不参与判定，避免把单测造的数据全吞掉
    assert not _inside_table(blk(3, 200.0, 300.0, "x", x0=72.0), table)


# --------------------------------------------------------------------------- #
# 合并进块流
# --------------------------------------------------------------------------- #

def test_inject_noop_without_tables() -> None:
    blocks = [blk(1, 100.0, 112.0, "正文")]
    assert inject_tables(blocks, []) is blocks


def test_inject_drops_flattened_and_places_by_y() -> None:
    """真实缺陷复现：pymupdf 把整张表压成一块，且页脚 y 比表大。"""
    header = blk(3, 34.0, 47.0, "页眉", x1=283.0)
    footer = blk(3, 793.0, 806.0, "- 第 3 页 -", x1=164.0)
    chapter = blk(3, 74.0, 90.0, "第二章  职级住宿标准", x1=225.0)
    intro = blk(3, 131.0, 142.0, "如下表所示。", x1=513.0)
    flattened = blk(
        3, 167.0, 486.0,
        "职级 \n城市级别 \n住宿标准 \nP4 \n一线 \n500", x1=445.0,
    )
    table = blk(
        3, 168.0, 472.5,
        "| 职级 | 城市级别 | 住宿标准 |\n| --- | --- | --- |\n| P4 | 一线 | 500 |",
        x0=107.6, x1=487.6, is_table=True,
    )
    # 故意按 pymupdf 的真实顺序：页眉、页脚、正文……
    blocks = [header, footer, chapter, intro, flattened]

    out = inject_tables(blocks, [table])

    assert flattened not in out, "压平的流水账必须被丢弃，否则表会进两次"
    assert [b.text for b in out] == [
        "页眉", "第二章  职级住宿标准", "如下表所示。", table.text, "- 第 3 页 -",
    ], "表要插在正文之后、页脚之前"


def test_inject_recovers_heading_glued_below_table() -> None:
    """表底下的小标题被 pymupdf 粘进表格块时，必须挑回来且排到表后面。

    这是实测踩到的：p4 的“2.3  超标与特例”被粘进城市表块，整块丢弃会
    静默丢正文，而沿用原 y0 又会让表拿到 2.3 的标题。
    """
    glued = blk(
        4, 133.0, 307.0,
        "城市 \n城市级别 \n北京 \n一线 \n2.3  超标与特例", x1=445.0,
    )
    table = blk(
        4, 133.7, 292.1,
        "| 城市 | 城市级别 |\n| --- | --- |\n| 北京 | 一线 |",
        x0=157.5, x1=437.7, is_table=True,
    )
    body = blk(4, 319.0, 330.0, "因会议、展会等原因……", x1=520.0)

    out = inject_tables([glued, body], [table])

    assert [b.text for b in out] == [
        table.text, "2.3  超标与特例", "因会议、展会等原因……",
    ]
    assert out[1].y0 > table.y1, "挑回来的标题要重新定位到表格下方"


def test_inject_keeps_tables_on_page_bottom() -> None:
    """表在页底、后面只有页脚以外的内容时，仍要落在页内。"""
    body = blk(2, 100.0, 112.0, "正文", x1=400.0)
    table = blk(2, 700.0, 800.0, "| a | b |", x0=100.0, x1=400.0, is_table=True)
    out = inject_tables([body], [table])
    assert out == [body, table]


# --------------------------------------------------------------------------- #
# 大表切片
# --------------------------------------------------------------------------- #

def test_expand_tables_splits_and_repeats_header() -> None:
    rows = ["| 职级 | 城市 |", "| --- | --- |"]
    rows += [f"| P{i} | 一线城市{i} |" for i in range(1, 21)]
    table = blk(1, 100.0, 500.0, "\n".join(rows), is_table=True, section="2.1  对照表")

    parts = expand_tables([table], limit=800, rows_per_part=6)

    assert len(parts) >= 4, "超过 rows_per_part 必须切开"
    for part in parts:
        lines = part.text.splitlines()
        assert lines[0].startswith("表 "), "每片首行标注表序号"
        assert lines[1].startswith("列："), "每片都带列摘要"
        assert any("城市级别" in ln or "一线城市" in ln for ln in lines[2:8]), "每片都有逐行白话"
        assert "| 职级 | 城市 |" in part.text, "每片都要重复表头"
        assert "| --- | --- |" in part.text
        assert part.is_table and part.section_title == "2.1  对照表"


def test_expand_tables_keeps_small_table_atomic() -> None:
    table = blk(1, 100.0, 200.0, "| a | b |\n| --- | --- |\n| 1 | 2 |", is_table=True)
    parts = expand_tables([table], limit=800)
    assert len(parts) == 1, "小表不切"
    assert parts[0].text.startswith("表 · 1 行"), "单片也要标行数"
    assert "| a | b |" in parts[0].text, "markdown 必须保留"


def test_row_sentence_is_generic() -> None:
    """逐行白话要能从表头通用生成，不能写死业务词。"""
    from app.services.ingest import _row_sentence

    assert _row_sentence(["职级", "城市级别", "标准"], ["P6", "一线", "780"]) == (
        "职级 P6，城市级别为一线，标准为780。"
    )
    assert _row_sentence(["城市", "级别"], ["西安", "二线"]) == "城市 西安，级别为二线。"
    assert _row_sentence(["A", "B"], ["x", ""]) == "A x。", "空单元格不输出"


# --------------------------------------------------------------------------- #
# 分块：表格自成一块
# --------------------------------------------------------------------------- #

def test_table_chunk_is_atomic_and_carries_section() -> None:
    para_before = blk(1, 100.0, 112.0, "前言正文。", section="2.1  对照")
    table = blk(
        1, 120.0, 300.0, "| 职级 | 标准 |\n| --- | --- |\n| P6 | 780 |",
        is_table=True, section="2.1  对照",
    )
    para_after = blk(1, 320.0, 332.0, "后记正文。", section="2.1  对照")

    chunks = chunk_blocks([para_before, table, para_after], chunk_size=400, overlap=80)

    assert len(chunks) == 3, "表格不能被并进前后段落"
    assert chunks[1]["text"].startswith("## 2.1  对照\n| 职级 | 标准 |")
    assert "前言正文。" not in chunks[1]["text"]
    assert "后记正文。" not in chunks[1]["text"]
    assert chunks[2]["text"] == "后记正文。", "overlap 不能把半张表带到下一块"


def test_merge_does_not_swallow_table() -> None:
    """merge_broken_lines 不能把表格 markdown 拼进流水账。"""
    from app.services.ingest import merge_broken_lines

    para = blk(1, 100.0, 112.0, "表格如下")
    table = blk(1, 115.0, 200.0, "| a | b |\n| --- | --- |", is_table=True)
    merged = merge_broken_lines([para, table])
    assert len(merged) == 2
    assert merged[1].text.startswith("| a | b |")


# --------------------------------------------------------------------------- #
# 集成：真实表格 PDF
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not TABLE_PDF.exists(), reason="表格语料未生成")
def test_parse_table_pdf_markdown_mode() -> None:
    chunks, result = parse_pdf(TABLE_PDF)

    assert result.tables == 2
    assert result.chunks == len(chunks)

    table_chunks = [c for c in chunks if "| --- |" in c["text"]]
    assert len(table_chunks) > 2, "大表会切成多段，每段都是 markdown"

    # 主表：所有分段都带章节标题与表头，且 24 行全部出现
    main_parts = [c for c in table_chunks if "住宿标准（元/人/晚）" in c["text"]]
    joined = "\n".join(c["text"] for c in main_parts)
    for c in main_parts:
        assert c["text"].startswith("## 2.1  职级与城市级别对照")
        assert "| 职级 | 城市级别 | 住宿标准（元/人/晚） |" in c["text"]
        assert c["section_title"] == "2.1  职级与城市级别对照"
    for level in ("P4", "P5", "P6", "P7", "P8", "P9", "M1", "M2"):
        for tier, value in zip(("一线", "二线", "其他"), {
            "P4": (500, 350, 250), "P5": (600, 420, 300), "P6": (780, 560, 400),
            "P7": (950, 700, 520), "P8": (1200, 900, 680), "P9": (1500, 1100, 850),
            "M1": (1700, 1300, 1000), "M2": (2000, 1600, 1200),
        }[level]):
            assert f"| {level} | {tier} | {value} |" in joined, f"{level}/{tier} 行丢了"

    # 压平后的流水账（单元格竖排）不能残留在任何 chunk 里
    for c in chunks:
        assert "\nP4\n一线\n500" not in c["text"]
        assert "示例科技有限公司 · 差旅住宿标准对照表" not in c["text"], "页眉要剔除"


@pytest.mark.skipif(not TABLE_PDF.exists(), reason="表格语料未生成")
def test_parse_table_pdf_off_mode_keeps_old_behaviour() -> None:
    chunks, result = parse_pdf(TABLE_PDF, table_mode="off")

    assert result.tables == 0
    assert all("| --- |" not in c["text"] for c in chunks), "off 模式不该产出 markdown"
    # 对照组同样剔页眉页脚，说明两臂只差表格处理
    for c in chunks:
        assert "示例科技有限公司 · 差旅住宿标准对照表" not in c["text"]


@pytest.mark.skipif(not WIDE_PDF.exists(), reason="宽表语料未生成")
def test_parse_wide_table_fills_merged_cells() -> None:
    """6-8 列宽表：纵向合并要摊平到每行，单元格内换行不能破坏 markdown。"""
    chunks, result = parse_pdf(WIDE_PDF)

    assert result.tables == 1
    table_chunks = [c for c in chunks if "| --- |" in c["text"]]
    assert len(table_chunks) > 1, "18 行的宽表必须切片"

    joined = "\n".join(c["text"] for c in table_chunks)
    data_rows = [
        line for line in joined.splitlines()
        if line.startswith("| P") or line.startswith("| M")
    ]
    assert len(data_rows) == 18, "18 行数据不能丢"
    for line in data_rows:
        cells = [x.strip() for x in line.strip("|").split("|")]
        assert len(cells) == 7, f"列数错位：{line}"
        assert all(cells), f"合并列没填满（合并单元格没摊平）：{line}"

    # 单元格内换行被压成一行内容，否则 markdown 行会被打断
    assert "补充医疗 意外险" in joined
    assert "补充医疗\n意外险" not in joined

    for c in table_chunks:
        assert c["text"].startswith("## 2.1  职级与城市级别对照")
        assert "| 职级 | 城市级别 | 通讯补贴 |" in c["text"]
        assert c["section_title"] == "2.1  职级与城市级别对照"


@pytest.mark.skipif(not WIDE_PDF.exists(), reason="宽表语料未生成")
def test_parse_wide_table_off_mode() -> None:
    """对照组：压平模式下既没有 markdown，合并列也是残缺的。"""
    chunks, result = parse_pdf(WIDE_PDF, table_mode="off")
    assert result.tables == 0
    assert all("| --- |" not in c["text"] for c in chunks)
    # 压平后单元格被按 x 列聚合，行结构不复存在：不应出现一行完整 7 列
    for c in chunks:
        assert c["text"].count("部门负责人") <= 1 or "| " not in c["text"]


def test_parse_table_pdf_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        parse_pdf(TABLE_PDF, table_mode="html")
