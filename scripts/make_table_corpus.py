r"""生成第 5 份语料：一份**真正带表格**的制度文档（用 Word 导出 PDF）。

## 为什么必须用 Word 而不是 pymupdf 画线

前 4 份语料是 `make_corpus.py` 用 pymupdf 的 insert_textbox 逐段写的，
里面没有表格。要验证"表格结构化"，语料必须是**真实表格**：

- 单元格有框线（pdfplumber 的 lines 策略要靠这些矢量线找格）
- 单元格是独立文本对象（pymupdf 提取时会散成多个 block，正是要修的问题）
- 有跨页/跨行的版面约束（Word 自己分页，不是我们手工排版）

所以这里用 python-docx 写 .docx，再用 Word COM 导出 PDF。
这正是"公司里真实制度文档"的生产路径。

## 表格设计（为什么是 24 行 × 3 列）

24 行 = 8 个职级 × 3 个城市级别，是**长表（long format）**：

    | 职级 | 城市级别 | 住宿标准（元/人/晚） |
    | P6   | 一线     | 780                 |
    | P6   | 二线     | 560                 |

选长表不选宽表，是因为长表把"哪个数字属于哪个职级+城市"完全压在
**二维结构**里：一旦退化成纯文本，同一行的 P6/一线/780 还算挨得近，
但"跨行对比"（P5 一线 vs P7 一线）就必须靠结构才能对上。
宽表（一行三列 500/350/250）反而靠列序就能猜到，测不出缺陷。

## 与既有语料的关系（刻意不制造矛盾）

员工手册 5.2 说"一线 500 / 二线 350 / 其他 250"。
本表的 P4 行**完全等于**这三个数，其余职级在其上上浮。
总则 1.2 明写"员工手册 5.2 为最低档，P4 及以下统一执行 P4 标准"，
所以新增这份文档**不会推翻**旧评估集里已有的住宿标准答案，
旧基线（4 份 / 54 chunk）仍可对比。

跑法：
    python scripts/make_table_corpus.py
输出：
    data/corpus_src/差旅住宿标准对照表.docx   （中间产物，便于复查版式）
    data/corpus/差旅住宿标准对照表.pdf        （入库语料）
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docx import Document  # noqa: E402
from docx.enum.table import WD_TABLE_ALIGNMENT  # noqa: E402
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK  # noqa: E402
from docx.oxml import OxmlElement  # noqa: E402
from docx.oxml.ns import qn  # noqa: E402
from docx.shared import Pt  # noqa: E402

SRC_DIR = ROOT / "data" / "corpus_src"
OUT_DIR = ROOT / "data" / "corpus"
DOCX_PATH = SRC_DIR / "差旅住宿标准对照表.docx"
PDF_PATH = OUT_DIR / "差旅住宿标准对照表.pdf"

# 第二份：6-8 列宽表（纵向合并单元格 + 单元格内换行）
WIDE_DOCX_PATH = SRC_DIR / "员工补贴与福利标准表.docx"
WIDE_PDF_PATH = OUT_DIR / "员工补贴与福利标准表.pdf"

HEADER = "示例科技有限公司 · 差旅住宿标准对照表（2026 版）"
WIDE_HEADER = "示例科技有限公司 · 员工补贴与福利标准表（2026 版）"
CN_FONT = "宋体"

# --------------------------------------------------------------------------- #
# 表格数据
# --------------------------------------------------------------------------- #

#: 长表：职级 × 城市级别 → 住宿标准（元/人/晚）
LEVELS = ["P4", "P5", "P6", "P7", "P8", "P9", "M1", "M2"]
CITY_TIERS = ["一线", "二线", "其他"]
#: 每个职级在（一线 / 二线 / 其他）三档的住宿上限
LODGING = {
    "P4": (500, 350, 250),     # 与员工手册 5.2 完全一致，故意不动
    "P5": (600, 420, 300),
    "P6": (780, 560, 400),
    "P7": (950, 700, 520),
    "P8": (1200, 900, 680),
    "P9": (1500, 1100, 850),
    "M1": (1700, 1300, 1000),
    "M2": (2000, 1600, 1200),
}

#: 城市分级
CITY_CLASS = [
    ("北京", "一线"), ("上海", "一线"), ("广州", "一线"), ("深圳", "一线"),
    ("杭州", "二线"), ("南京", "二线"), ("成都", "二线"), ("武汉", "二线"),
    ("西安", "二线"), ("苏州", "二线"),
    ("拉萨", "其他"), ("乌鲁木齐", "其他"),
]

# --------------------------------------------------------------------------- #
# 排版工具
# --------------------------------------------------------------------------- #

def _set_cn_font(run, size: float, bold: bool = False) -> None:
    """python-docx 默认西文字体，中文必须显式指定 eastAsia，否则 Word 用默认宋体/等线。"""
    run.font.name = CN_FONT
    run.font.size = Pt(size)
    run.bold = bold
    run._element.rPr.rFonts.set(qn("w:eastAsia"), CN_FONT)


def _para(doc_or_cell, text: str = "", size: float = 10.5, bold: bool = False,
          align=None, space_after: float = 4) -> None:
    p = doc_or_cell.add_paragraph()
    if align is not None:
        p.alignment = align
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.line_spacing = 1.25
    if text:
        _set_cn_font(p.add_run(text), size, bold)


def _page_break(doc) -> None:
    p = doc.add_paragraph()
    p.add_run().add_break(WD_BREAK.PAGE)


def _field(paragraph, code: str) -> None:
    """插入 Word 域（PAGE / NUMPAGES），导出 PDF 时由 Word 求值。"""
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {code} "
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(end)
    _set_cn_font(run, 8.5)


def _header_footer(section, header_text: str = HEADER) -> None:
    """页眉页脚：必须和 make_corpus.py 的版式同构，否则测不到页眉页脚剔除逻辑。"""
    hp = section.header.paragraphs[0]
    hp.text = ""
    _set_cn_font(hp.add_run(header_text), 8.5)

    fp = section.footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.LEFT
    fp.text = ""
    _set_cn_font(fp.add_run("- 第 "), 8.5)
    _field(fp, "PAGE")
    _set_cn_font(fp.add_run(" 页 / 共 "), 8.5)
    _field(fp, "NUMPAGES")
    _set_cn_font(fp.add_run(" 页 -"), 8.5)


def _cell_lines(cell, text: str, size: float, bold: bool = False) -> None:
    """往单元格里写可能带换行的文本（用软换行，不新增段落）。

    为什么故意留换行：真实制度表里"商业保险方案"这种格经常写成
    "补充医疗 / 意外险"多行。这种格是压平提取的重灾区——pymupdf
    会把两行当两个独立行，直接把后面的列顶错位。
    """
    p = cell.paragraphs[0]
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = 1.0
    for i, line in enumerate(text.split("\n")):
        run = p.add_run(line)
        _set_cn_font(run, size, bold)
        if i < len(text.split("\n")) - 1:
            run.add_break()


def _table(doc, rows: list[list[str]], widths: list[float]) -> None:
    """画一张带框线的表格。

    用 Table Grid 样式：Word 会为每个单元格画 0.5pt 实线，
    导出 PDF 后这些线就是 pdfplumber 用来识别表格的 ruling lines。
    """
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    for r_idx, row in enumerate(rows):
        for c_idx, value in enumerate(row):
            cell = table.cell(r_idx, c_idx)
            cell.text = ""
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.0
            if r_idx == 0:
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _set_cn_font(p.add_run(value), 9, bold=(r_idx == 0))
            cell.width = Pt(widths[c_idx])


# --------------------------------------------------------------------------- #
# 正文
# --------------------------------------------------------------------------- #

def build_docx() -> Path:
    doc = Document()

    section = doc.sections[0]
    section.page_width = Pt(595)     # A4，和前 4 份语料一致
    section.page_height = Pt(842)
    section.top_margin = Pt(72)
    section.bottom_margin = Pt(72)
    section.left_margin = Pt(72)
    section.right_margin = Pt(72)
    _header_footer(section)

    # ---- 封面 ----
    _para(doc, "", space_after=24)
    _para(doc, "示例科技有限公司", 20, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, space_after=10)
    _para(doc, "差旅住宿标准对照表", 26, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, space_after=10)
    _para(doc, "2026 年版", 14, align=WD_ALIGN_PARAGRAPH.CENTER, space_after=30)
    _para(doc, "本表依据《员工手册》5.2 条与《费用报销管理办法》2.2 条制定，")
    _para(doc, "将住宿标准按职级与城市级别进一步细化，供出差申请与报销审核使用。")
    _page_break(doc)

    # ---- 第一章 ----
    _para(doc, "第一章  总则", 15, bold=True, space_after=10)
    _para(doc, "1.1  适用范围", 12, bold=True)
    _para(doc, "本表适用于公司全体正式员工。实习生、劳务派遣人员出差住宿统一按其他城市"
               "标准执行，超出部分由用工部门自行承担。")
    _para(doc, "1.2  与既有制度的关系", 12, bold=True)
    _para(doc, "《员工手册》5.2 条规定的住宿标准是本表的最低档，对应 P4 及以下职级。"
               "本表在其基础上按职级逐级上浮，两者不冲突；P4 以下职级统一执行 P4 标准，"
               "不设更低的档次。")
    _para(doc, "1.3  报销要求", 12, bold=True)
    _para(doc, "住宿费按实际发生额报销，须提供酒店发票与入住水单。实际发生额低于标准的"
               "据实报销，不补差额；超出标准的部分由员工个人承担。同性别员工同期前往"
               "同一城市的，原则上应合住一间。")
    _page_break(doc)

    # ---- 第二章 2.1：主表（24 行）----
    _para(doc, "第二章  职级住宿标准", 15, bold=True, space_after=10)
    _para(doc, "2.1  职级与城市级别对照", 12, bold=True)
    _para(doc, "各职级在不同城市级别的住宿标准（元/人/晚）如下表所示。表中未列明的职级，"
               "按相邻较低职级执行。")

    rows: list[list[str]] = [["职级", "城市级别", "住宿标准（元/人/晚）"]]
    for level in LEVELS:
        for tier, value in zip(CITY_TIERS, LODGING[level]):
            rows.append([level, tier, str(value)])
    _table(doc, rows, [90, 110, 180])
    _page_break(doc)

    # ---- 2.2 城市分级 ----
    _para(doc, "2.2  城市分级", 12, bold=True)
    _para(doc, "住宿标准按出差目的地所属城市级别执行，主要城市分级如下表所示。"
               "表中未列明的国内城市按其他城市执行；境外城市不适用本表，按目的地"
               "另行审批。")
    city_rows: list[list[str]] = [["城市", "城市级别"]]
    city_rows += [[city, tier] for city, tier in CITY_CLASS]
    _table(doc, city_rows, [140, 140])

    # ---- 2.3 超标与特例 ----
    _para(doc, "2.3  超标与特例", 12, bold=True, space_after=6)
    _para(doc, "因会议、展会等原因导致目的地酒店价格普遍上浮的，可凭会议通知或展会报价单"
               "申请上浮 30%，由分管副总审批。连续出差超过 7 天的，第 8 天起住宿费按"
               "对应标准的 80% 报销。")
    _page_break(doc)

    # ---- 第三章 ----
    _para(doc, "第三章  交通与餐补", 15, bold=True, space_after=10)
    _para(doc, "3.1  城市间交通", 12, bold=True)
    _para(doc, "P6 及以下职级乘坐高铁二等座或飞机经济舱；P7 至 P9 可乘坐高铁一等座；"
               "M1 及以上可乘坐飞机公务舱。超出上述标准的部分由个人承担。")
    _para(doc, "3.2  市内交通", 12, bold=True)
    _para(doc, "市内交通凭票据实报销，单日上限 100 元。机场、车站往返可乘坐出租车或"
               "网约车，单次金额不超过 200 元，报销时须注明起终点。")
    _para(doc, "3.3  餐费补贴", 12, bold=True)
    _para(doc, "出差期间餐费补贴按职级发放：P4 至 P6 每人每天 100 元；P7 至 P9 每人每天"
               "150 元；M1 及以上每人每天 200 元。餐费补贴按出差自然天数计算，不再另行"
               "报销餐饮发票。")
    _para(doc, "3.4  附则", 12, bold=True)
    _para(doc, "本表由财务部负责解释，自 2026 年 3 月 1 日起施行。此前发布的差旅住宿"
               "标准与本表不一致的，以本表为准。")

    SRC_DIR.mkdir(parents=True, exist_ok=True)
    doc.save(str(DOCX_PATH))
    return DOCX_PATH


# --------------------------------------------------------------------------- #
# 第二份：6-8 列宽表（纵向合并 + 单元格内换行）
#
# 为什么必须再造一份：第一份是 3 列窄表，压平后"职级 ⏎ 城市 ⏎ 金额"的阅读
# 顺序恰好完整，模型靠数数就能复原。要验证结构化的上限，必须用 pymupdf
# 压平后会**真正错位**的表：6-8 列 + 纵向合并（合并列只在块首出现一次）
# + 单元格内换行（一个格占多个文本行）。
# --------------------------------------------------------------------------- #

WIDE_LEVELS = ["P5", "P6", "P7", "P8", "M1", "M2"]
WIDE_TIERS = ["一线", "二线", "其他"]
WIDE_COMM = {"P5": 100, "P6": 150, "P7": 200, "P8": 300, "M1": 400, "M2": 500}
WIDE_TRANS = {
    "P5": (300, 250, 200), "P6": (450, 380, 300), "P7": (600, 500, 400),
    "P8": (800, 650, 500), "M1": (1000, 800, 600), "M2": (1200, 950, 750),
}
WIDE_CHECKUP = {"P5": 1200, "P6": 1600, "P7": 2000, "P8": 2600, "M1": 3500, "M2": 4500}
#: 单元格内换行（用软换行写入），行数随职级递增
WIDE_INSURANCE = {
    "P5": "补充医疗\n意外险",
    "P6": "补充医疗\n意外险",
    "P7": "补充医疗\n意外险\n重疾险",
    "P8": "补充医疗\n意外险\n重疾险",
    "M1": "补充医疗\n意外险\n重疾险\n门诊医疗",
    "M2": "补充医疗\n意外险\n重疾险\n门诊医疗",
}
WIDE_APPROVER = {
    "P5": "部门负责人", "P6": "部门负责人",
    "P7": "分管副总", "P8": "分管副总",
    "M1": "总经理", "M2": "总经理",
}


def build_wide_docx() -> Path:
    """生成《员工补贴与福利标准表》（6-8 列宽表）。

    内容刻意选「补贴/福利」：现有 4 份语料完全没写过通讯补贴、交通补贴、
    体检、商业保险，所以新增这份文档**不会推翻**旧评估集任何一道题的答案。
    """
    doc = Document()

    section = doc.sections[0]
    section.page_width = Pt(595)
    section.page_height = Pt(842)
    section.top_margin = Pt(72)
    section.bottom_margin = Pt(72)
    section.left_margin = Pt(72)
    section.right_margin = Pt(72)
    _header_footer(section, WIDE_HEADER)

    # ---- 封面 ----
    _para(doc, "", space_after=24)
    _para(doc, "示例科技有限公司", 20, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, space_after=10)
    _para(doc, "员工补贴与福利标准表", 24, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, space_after=10)
    _para(doc, "2026 年版", 14, align=WD_ALIGN_PARAGRAPH.CENTER, space_after=30)
    _para(doc, "本表规定通讯补贴、交通补贴、年度体检与商业保险的发放标准，")
    _para(doc, "按职级与工作地城市级别确定，是差旅报销之外的长期福利。")
    _page_break(doc)

    # ---- 第一章 ----
    _para(doc, "第一章  总则", 15, bold=True, space_after=10)
    _para(doc, "1.1  适用范围", 12, bold=True)
    _para(doc, "本表适用于与公司签订劳动合同的全体正式员工。实习生、劳务派遣人员不适用"
               "本表，其补贴由用工部门自行确定。")
    _para(doc, "1.2  与既有制度的关系", 12, bold=True)
    _para(doc, "本表规定的是长期福利，不与《员工手册》第五章的费用报销重复。出差期间的"
               "住宿与餐费按差旅制度执行，出差当月不再重复发放交通补贴。")
    _para(doc, "1.3  发放方式", 12, bold=True)
    _para(doc, "通讯补贴与交通补贴按月随工资发放，当月缺勤（含事假、病假）累计超过 "
               "10 个工作日的按半月计发。年度体检与商业保险按自然年度统一办理，"
               "当年度未使用的体检额度不结转、不折现。")
    _page_break(doc)

    # ---- 第二章 2.1：宽表 ----
    _para(doc, "第二章  补贴标准", 15, bold=True, space_after=10)
    _para(doc, "2.1  职级与城市级别对照", 12, bold=True)
    _para(doc, "各类补贴按职级与工作地城市级别确定，标准如下表所示（通讯补贴、交通补贴"
               "单位为元/月，体检额度单位为元/年）。表中未列明的职级，按相邻较低职级执行；"
               "“商业保险”一栏列出的项目为该职级当年度可享受的全部保障。")

    rows: list[list[str]] = [[
        "职级", "城市级别", "通讯补贴", "交通补贴", "体检额度", "商业保险", "审批人",
    ]]
    for level in WIDE_LEVELS:
        for i, tier in enumerate(WIDE_TIERS):
            first = i == 0
            rows.append([
                level if first else "",
                tier,
                str(WIDE_COMM[level]) if first else "",
                str(WIDE_TRANS[level][i]),
                str(WIDE_CHECKUP[level]) if first else "",
                WIDE_INSURANCE[level] if first else "",
                WIDE_APPROVER[level] if first else "",
            ])

    _wide_table(
        doc,
        rows,
        widths=[46, 52, 62, 62, 62, 100, 66],
        merge_cols=[0, 2, 4, 5, 6],
        block=3,
    )
    _page_break(doc)

    # ---- 2.2 / 2.3 ----
    _para(doc, "2.2  城市级别认定", 12, bold=True)
    _para(doc, "一线城市：北京、上海、广州、深圳。二线城市：杭州、南京、成都、武汉、"
               "西安、苏州。其他城市：上述以外的国内城市。")
    _para(doc, "工作地以劳动合同约定的办公地为准。异地办公连续满 3 个月的，自第 4 个月"
               "起按新城市级别执行。")
    _para(doc, "2.3  调整与生效", 12, bold=True)
    _para(doc, "职级发生调整的，补贴自职级生效的次月起按新标准执行；城市级别发生变化的"
               "同样自次月起执行。补贴标准每年 4 月复核一次，复核结果经总经理审批后公布。")
    _page_break(doc)

    # ---- 第三章 ----
    _para(doc, "第三章  体检与商业保险", 15, bold=True, space_after=10)
    _para(doc, "3.1  年度体检", 12, bold=True)
    _para(doc, "体检额度见表 2.1，超出额度的部分由员工个人承担。体检须在公司指定机构进行，"
               "未在指定机构体检的费用不予报销。入职不满 3 个月的员工，体检顺延至次年度。")
    _para(doc, "3.2  商业保险", 12, bold=True)
    _para(doc, "保障方案见表 2.1，自入职满 3 个月的次月 1 日生效，离职当月终止。员工本人"
               "以外的家属保障须另行申请家属保险计划，不在本表范围内。")
    _para(doc, "3.3  附则", 12, bold=True)
    _para(doc, "本表由人力资源部负责解释，自 2026 年 4 月 1 日起施行。此前发布的补贴标准"
               "与本表不一致的，以本表为准。")

    SRC_DIR.mkdir(parents=True, exist_ok=True)
    doc.save(str(WIDE_DOCX_PATH))
    return WIDE_DOCX_PATH


def _wide_table(
    doc,
    rows: list[list[str]],
    widths: list[float],
    merge_cols: list[int],
    block: int = 3,
) -> None:
    """带纵向合并的表格：merge_cols 里的列按 block 行为一组上下合并。

    合并列只在每组的第一行写字，其余留空再 merge——python-docx 合并会把
    两个格的内容拼起来，不先清空会变成"部门负责人部门负责人"。
    """
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False

    for r_idx, row in enumerate(rows):
        for c_idx, value in enumerate(row):
            cell = table.cell(r_idx, c_idx)
            cell.text = ""
            cell.width = Pt(widths[c_idx])
            if not value:
                continue
            # 表头居中，正文左对齐（金额列也左对齐，和 Word 默认的表格一致）
            if r_idx == 0:
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _cell_lines(cell, value, 9, bold=(r_idx == 0))

    # 纵向合并（跳过表头行）
    total = len(rows)
    for start in range(1, total, block):
        end = min(start + block - 1, total - 1)
        if end <= start:
            continue
        for c in merge_cols:
            table.cell(start, c).merge(table.cell(end, c))


def docx_to_pdf(docx_path: Path, pdf_path: Path) -> Path:
    """用本机 Word 导出 PDF（真实生产路径）。

    Word COM 的坑：
    - 必须 DisplayAlerts=0，否则字体缺失/版式异常会弹模态框卡住脚本；
    - SaveAs 的 FileFormat 用 17（wdFormatPDF）；
    - 一定要在 finally 里 Quit，否则 WINWORD.EXE 常驻，下次 Open 会拿到只读副本。
    """
    import pythoncom
    import win32com.client

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pythoncom.CoInitialize()
    word = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        doc = word.Documents.Open(str(docx_path), ReadOnly=False)
        try:
            doc.SaveAs(str(pdf_path), FileFormat=17)
        finally:
            doc.Close(SaveChanges=0)
    finally:
        if word is not None:
            word.Quit()
        pythoncom.CoUninitialize()
    return pdf_path


def main() -> int:
    for build, to_pdf, docx_path, pdf_path in (
        (build_docx, docx_to_pdf, DOCX_PATH, PDF_PATH),
        (build_wide_docx, docx_to_pdf, WIDE_DOCX_PATH, WIDE_PDF_PATH),
    ):
        d = build()
        print(f"docx: {d} ({d.stat().st_size / 1024:.1f} KB)")
        pdf = to_pdf(d, pdf_path)

        import pymupdf

        doc = pymupdf.open(str(pdf))
        try:
            pages = doc.page_count
            chars = sum(len(p.get_text("text")) for p in doc)
        finally:
            doc.close()
        print(f"pdf : {pdf} ({pdf.stat().st_size / 1024:.1f} KB, "
              f"{pages} 页, {chars} 字符)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
