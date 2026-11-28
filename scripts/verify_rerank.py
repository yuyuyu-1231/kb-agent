"""scripts/verify_rerank.py — 用真实模型对比"开/关重排"的排序与耗时。

为什么不用 Qdrant：

    这次要验的是"重排能不能改变排序"，不是"Qdrant 好不好用"。
    用真 Embedder 算向量、本地算余弦相似度当召回，就足够构成基线，
    而且能复现（不依赖容器状态）。

    两个模型都是真的：
      - 向量：bge-small-zh-v1.5（项目主力，512 维）
      - 重排：bge-reranker-v2-m3-int8（本次新增，570MB）

    首次运行会下 570MB，之后走缓存（E:\\DevCaches\\fastembed）。

用法：
    python scripts/verify_rerank.py
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from app.services.rerank import Reranker  # noqa: E402

# 候选段落。除了 6 个业务段落，还加 14 条弱相关噪声，凑到 20 条，
# 让“召回 20 取 top5”的链路更接近真实场景（也让耗时更有参考价值）。
CANDIDATES = [
    ("A_入职满一年", "员工入职满一年后可享受带薪年假 5 天，满三年 10 天，满十年 15 天。"),
    ("B_病假", "病假需提供二级以上医院证明，连续病假超过 3 天需报直属主管审批。"),
    ("C_试用期年假", "试用期员工入职当月起即可享受年假，按当年在职月数折算，不满 1 天按 1 天计。"),
    ("D_婚假", "婚假 10 天，需在领证后一年内使用，逾期作废。"),
    ("E_调休", "加班可申请调休，调休需在 3 个月内使用，逾期视为放弃。"),
    ("F_报销时限", "报销单需在费用发生后 30 天内提交，跨月提交需附情况说明。"),
    # ---- 以下为噪声：和年假/报销都只沾一点边 ----
    ("G_产假", "产假 158 天，难产增加 15 天，多胞胎每多一个增加 15 天。"),
    ("H_陪产假", "男职工配偶生育可享陪产假 15 天，需在配偶分娩后 3 个月内休完。"),
    ("I_丧假", "直系亲属去世可享丧假 3 天，需提供死亡证明。"),
    ("J_事假", "事假按日扣除当日工资，全年累计不得超过 15 天。"),
    ("K_出差补贴", "出差住宿标准：一线城市 500 元/晚，其他城市 350 元/晚。"),
    ("L_交通费", "市内交通费凭票报销，单次超过 100 元需提前审批。"),
    ("M_餐补", "工作日餐补 20 元/天，随当月工资发放。"),
    ("N_社保", "社保基数按上年度月平均工资核定，每年 7 月调整。"),
    ("O_公积金", "公积金缴存比例 12%，单位和个人各承担一半。"),
    ("P_考勤打卡", "上下班需在钉钉打卡，漏打卡当月补卡不得超过 3 次。"),
    ("Q_迟到", "每月迟到累计超过 3 次扣发当日绩效。"),
    ("R_年检", "公司营业执照年检需在每年 6 月 30 日前完成。"),
    ("S_会议室", "会议室需提前一天在系统预约，超时 15 分钟自动释放。"),
    ("T_门禁", "门禁卡遗失需当日挂失，补办工本费 30 元。"),
]

# 三个 query，分别测三种情况：
#   q1 有关键词冲突（试用期 vs 满一年）——最考验交叉编码器
#   q2 有字面陷阱（年假 vs 病假/婚假）
#   q3 完全跨主题（报销），看会不会误把年假段落排上来
QUERIES = [
    ("试用期能休年假吗", "C_试用期年假"),
    ("一年有几天年假", "A_入职满一年"),
    ("报销单多久内要交", "F_报销时限"),
]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb + 1e-9)


async def main() -> int:
    from app.infra.embedding import Embedder

    print("=" * 70)
    print("1. 加载向量模型（bge-small-zh-v1.5）")
    t0 = time.perf_counter()
    embedder = Embedder.from_settings(type("S", (), {
        "embed_model": "BAAI/bge-small-zh-v1.5",
        "embed_dim": 512,
        "embed_query_instruction": "为这个句子生成表示以用于检索相关文章：",
    })())
    await embedder.embed_query("预热")
    print(f"   ✓ 就绪 {(time.perf_counter() - t0):.1f}s")

    print("\n2. 编码 6 个候选段落")
    t0 = time.perf_counter()
    cand_vecs = await embedder.embed_passages([t for _, t in CANDIDATES])
    print(f"   ✓ {(time.perf_counter() - t0) * 1000:.0f}ms")

    print("\n3. 加载重排模型（bge-reranker-v2-m3-int8，首次会下 570MB）")
    t0 = time.perf_counter()
    reranker = Reranker(model_name="BAAI/bge-reranker-v2-m3-int8")
    warm = await reranker.warmup()
    print(f"   ✓ 就绪 {(time.perf_counter() - t0):.1f}s   自检={warm['ok']}")

    print("\n" + "=" * 70)
    print("4. 逐条对比：向量召回 vs 重排后")
    print("=" * 70)

    top_k = 5

    all_ok = True
    all_changed = False
    for q, expected in QUERIES:
        qv = await embedder.embed_query(q)
        scored = [
            {"key": k, "text": t, "score": cosine(qv, v)}
            for (k, t), v in zip(CANDIDATES, cand_vecs)
        ]
        scored.sort(key=lambda x: x["score"], reverse=True)

        # 关闭重排：向量前 5
        t0 = time.perf_counter()
        baseline = scored[: top_k]
        t_vec = (time.perf_counter() - t0) * 1000

        # 开启重排：召回 20 条 → cross-encoder 取前 5
        t0 = time.perf_counter()
        reranked = await reranker.rerank(q, scored, top_k=top_k)
        t_rr = (time.perf_counter() - t0) * 1000

        vec_keys = [h["key"] for h in baseline]
        rr_keys = [h["key"] for h in reranked]
        # 位置变化数：同一个 key 在两个列表里的下标差的总和
        pos_change = sum(
            abs(vec_keys.index(k) - rr_keys.index(k))
            for k in vec_keys
            if k in rr_keys
        )
        # 新进入 top5 的条目
        new_in = [k for k in rr_keys if k not in vec_keys]

        print(f"\n【{q}】期望答案：{expected}")
        print(f"  关闭重排（向量 top5）  耗时 {t_vec:.1f}ms")
        for i, h in enumerate(baseline, 1):
            mark = " ← 期望" if h["key"] == expected else ""
            print(f"    {i}. {h['key']:<12} vec={h['score']:.4f}{mark}")
        print(f"  开启重排（召回 20 → top5）  耗时 {t_rr:.0f}ms")
        for i, h in enumerate(reranked, 1):
            mark = " ← 期望" if h["key"] == expected else ""
            print(f"    {i}. {h['key']:<12} rerank={h['rerank_score']:+.4f}{mark}")

        print(f"  top5 位置变化量：{pos_change}" + (f"   新进入：{', '.join(new_in)}" if new_in else ""))
        print(f"  期望答案排名：向量第 {vec_keys.index(expected) + 1 if expected in vec_keys else '未进'}"
              f" → 重排第 {rr_keys.index(expected) + 1 if expected in rr_keys else '未进'}")
        if pos_change > 0:
            all_changed = True
        if expected in vec_keys and expected in rr_keys:
            if vec_keys.index(expected) > rr_keys.index(expected):
                pass  # 重排把期望答案往上提了，好

    print("\n" + "=" * 70)
    print("结论")
    print("=" * 70)
    if all_changed:
        print("  ✓ 重排改变了排序（top5 的位置有变化）")
    else:
        print("  ⚠ 三个 query 的 top5 完全没变——说明这批数据向量已经排得很准，")
        print("    或重排模型对这个领域不敏感")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
