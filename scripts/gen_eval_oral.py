"""scripts/gen_eval_oral.py — 生成 30 条口语化变体（data/eval_oral.jsonl）。

为什么要做这件事：

    原评估集（D01-D100、V01-V45）的问题措辞和文档很接近，
    比如文档写"年休假天数按累计工作年限确定"，题目就问"年假有多少天"。
    这种"词汇高度重合"的问答，向量模型几乎必中，Recall 会虚高。

    真实用户不会这么问。他们会说"我干了三年能歇几天啊"。

    所以这里把 30 条原题改写成口语版：只改问法，不动 expected_sources 和 key_points。
    这样 Recall 的判定标准完全一致，唯一变量是"问题措辞变口语了"。

    如果 Recall 因此下降，说明"检索对措辞敏感"——这是真实结论，不是数据造假。

设计约束：

    1. 只改写"能答"的题（answerable=full），不碰应拒答 / 应建单的
    2. expected_sources 从原题照抄，保证 chunk_index 完全对齐
    3. 覆盖 12 个 section，避免全是年假
    4. id 从 O01 开始，和 D/V 系列区分开

用法：
    python scripts/gen_eval_oral.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

# (口语化问题, 原题的 doc_id, 原题的 section_title)
# 写法说明：
#   - 带"我"、带语气词、带具体场景（"下个月结婚""上个月打车"）
#   - 不出现文档里的书面词（"年休假天数" → "能歇几天"）
ORAL: list[tuple[str, str, str]] = [
    # ---- 3.1 年休假（员工手册）----
    ("我干了三年了，一年能歇几天啊", "员工手册", "3.1  年休假"),
    ("去年剩的年假没休完，过了年就作废了吗", "员工手册", "3.1  年休假"),
    ("试用期这几个月，年假算不算我的", "员工手册", "3.1  年休假"),
    ("我工龄十几年了，年假是不是比新来的多", "员工手册", "3.1  年休假"),
    ("年假必须一次休完吗，能不能分几次用", "员工手册", "3.1  年休假"),
    # ---- 3.2 病假 ----
    ("我发烧想请假，是不是必须去医院开单子", "员工手册", "3.2  病假"),
    ("请半个月病假，工资要扣多少啊", "员工手册", "3.2  病假"),
    ("病假条找社区医院开行吗", "员工手册", "3.2  病假"),
    ("我请了一个多月病假，回来上班前还要办啥手续", "员工手册", "3.2  病假"),
    ("病假期间工资是按全额发还是打折", "员工手册", "3.2  病假"),
    # ---- 5.1 报销时限 / 5.3 审批流程 / 5.2 差旅标准 ----
    ("上个月的打车票，现在还能报吗", "员工手册", "5.1  报销时限"),
    ("我去年 12 月的发票，今年还能报不", "员工手册", "5.1  报销时限"),
    ("报个六千块的东西，得谁签字啊", "员工手册", "5.3  审批流程"),
    ("报销交上去多久能到账", "员工手册", "5.1  报销时限"),
    ("报销单子要过几道手才批下来", "员工手册", "5.3  审批流程"),
    ("出差住宿超标准了，多出来的钱谁掏", "员工手册", "5.2  差旅标准"),
    # ---- 7.2 迟到与早退 / 2.2 旷工 ----
    ("我今天迟到了 20 分钟，扣多少钱", "员工手册", "7.2  迟到与早退"),
    ("迟到几次会没全勤奖", "员工手册", "7.2  迟到与早退"),
    ("迟到五分钟也扣钱吗", "员工手册", "7.2  迟到与早退"),
    ("迟到超过半小时，算半天事假还是一天", "员工手册", "7.2  迟到与早退"),
    ("连着三天没去也没请假，公司能直接开我吗", "考勤与休假管理办法", "2.2  迟到、早退与旷工"),
    # ---- 3.3 婚假与产假 ----
    ("我下个月结婚，能休几天假", "员工手册", "3.3  婚假与产假"),
    ("我算晚婚吗，能多休几天不", "员工手册", "3.3  婚假与产假"),
    ("老婆生孩子，我能休几天", "员工手册", "3.3  婚假与产假"),
    ("产假是多少天", "员工手册", "3.3  婚假与产假"),
    # ---- 7.1 工作时间 / 7.3 加班 ----
    ("咱们几点上班几点下班，中午歇多久", "员工手册", "7.1  工作时间"),
    ("周末加班给几倍工资", "员工手册", "7.3  加班"),
    ("周末加班了，能换调休吗，多久内要用掉", "员工手册", "7.3  加班"),
    ("工作日加班到几点算加班，钱怎么算", "员工手册", "7.3  加班"),
    # ---- 3.2 年休假（考勤办法，和员工手册是两份文档）----
    ("年假我想连休四天，得提前几天说，找谁批", "考勤与休假管理办法", "3.2  年休假"),
]


def main() -> int:
    data_dir = PROJECT / "data"
    source = data_dir / "eval_set.jsonl"
    out = data_dir / "eval_oral.jsonl"

    items = [json.loads(ln) for ln in source.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def find_source(doc: str, sec: str) -> dict | None:
        """按 (doc_id, section_title) 找原题，拿它的 expected_sources。"""
        for it in items:
            srcs = it.get("expected_sources") or []
            if isinstance(srcs, dict):
                srcs = [srcs]
            for s in srcs:
                if s.get("doc_id") == doc and s.get("section_title") == sec:
                    return it
        return None

    rows: list[dict] = []
    missing: list[str] = []
    for i, (q, doc, sec) in enumerate(ORAL, 1):
        src = find_source(doc, sec)
        if src is None:
            missing.append(f"{doc} / {sec}")
            continue
        rows.append({
            "id": f"O{i:02d}",
            "type": "direct",
            "answerable": "full",
            "question": q,
            "expected_answer": src.get("expected_answer", ""),
            "key_points": src.get("key_points", []),
            "expected_sources": src.get("expected_sources"),
            "expected_action": "answer",
            "must_not": "",
            "notes": f"口语化变体，改写自 {src.get('id')}",
            "batch": "oral",
            "_source_id": src.get("id"),
        })

    if missing:
        print("✗ 以下主题找不到原题，需要检查 section_title 拼写：")
        for m in missing:
            print(f"    {m}")
        return 1

    out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )

    print(f"✓ 已生成 {out}   共 {len(rows)} 条")
    print()
    print("=== 逐条预览（口语化问题 ← 原题 id / 章节）===")
    for r in rows:
        srcs = r["expected_sources"]
        if isinstance(srcs, dict):
            srcs = [srcs]
        sec = srcs[0].get("section_title", "?")
        print(f"  {r['id']}  {r['question']:<30}  ← {r['_source_id']}  {sec}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
