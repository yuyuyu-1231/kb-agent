"""app/services/hybrid.py — BM25 + 向量融合（混合检索）。

## 为什么需要它

稠密向量擅长「意思接近」，不擅长「精确串」。表格题把这件事放大到极致：

    问：P6 去哪出差住宿多少钱
    向量：命中《员工手册》5.2「一线 500 元」（语义最近）
    BM25：命中对照表里的「P6 … 一线 … 780」（P6 只在那张表里出现过）

所以两条路必须一起走：向量管语义，BM25 管 P6 / 780 / 西安 这种**只出现一次
的精确串**。窄表 8 题实测答案覆盖 0.771 → 1.000，宽表 0.119 → 0.857
（数据见 docs/TABLES.md 与 docs/HYBRID.md）。

## 为什么自己写 BM25，不引 rank_bm25

1. 依赖里明确说不引 torch / pandas，多一个纯算法库也没必要——BM25 只有 40 行；
2. 中文分词不能靠英文 tokenizer。这里用**字符 bigram**（"住宿" "宿标" "标准"），
   不引 jieba：知识库里全是 "P6""一线""780" 这种短实体，bigram 已经能命中，
   而分词边界错误会制造假匹配（踩过——"长沙"被切成"长/沙"导致误命中）；
3. 需要按 doc_name 过滤，自己写的倒排表才能带上这个条件。

## 已知边界

- **进程内内存索引**：全量 chunk 拉到本地建倒排，`scroll_all` 一次读上千条
  payload。当前语料 76～88 chunk，毫秒级；涨到 10 万 chunk 就不该这么做，
  应该换 Qdrant 稀疏向量或独立的 BM25 服务。
- **语料变化靠 count() 发现**：新增/删除文档后 chunk 数变了才重建索引。
  改了同一份文档但 chunk 数恰好不变（极罕见）会用到旧索引，重启即恢复。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

# 英文/数字整串，允许内部带 . - _：P6、780、30%、9.8、bge-small、v1.5
# 为什么不能拆成 [A-Za-z]+|\d+：那样 "P6" 会变成 "p" + "6"，
# 而 P6 恰好是表格题里最关键的区分符——一拆就等于把精确串能力废掉。
_TOKEN_ALNUM = re.compile(r"[A-Za-z0-9]+(?:[.\-_][A-Za-z0-9]+)*%?")
# 非中文分隔符
_TOKEN_CN_SPLIT = re.compile(r"[^\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """英文/数字整串 + 中文 bigram（整段只有一个字时保留单字）。

    中文为什么用 bigram：不引 jieba。“住宿”“西安”这类 bigram 的 IDF 已经
    足够区分文档，而分词边界错误会造成假匹配（“长沙”被切成“长/沙”）。
    单字只在整段就只有一个字时保留（比如问“税”），避免零命中。
    """
    if not text:
        return []
    out: list[str] = [m.group(0).lower() for m in _TOKEN_ALNUM.finditer(text)]
    for seg in _TOKEN_CN_SPLIT.split(text):
        if not seg:
            continue
        if len(seg) == 1:
            out.append(seg)
            continue
        out.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    return out


class BM25Index:
    """极简 BM25（项目自选 k1=1.5, b=0.75；Lucene 默认是 k1=1.2, b=0.75）。

    结构：行号 -> token 列表。行号与调用方给的 chunks 列表一一对应，
    查完用行号回表拿原文，不复制正文。
    """

    def __init__(self, docs: list[list[str]], *, k1: float = 1.5, b: float = 0.75) -> None:
        self.docs = docs
        self.k1 = k1
        self.b = b
        self.n_docs = len(docs)
        self.avg_len = sum(len(d) for d in docs) / max(self.n_docs, 1)
        self.df: Counter = Counter()
        for d in docs:
            self.df.update(set(d))
        # 词频表预先算好：一次检索要扫全部文档，现场 Counter 会慢一个量级
        self._tf: list[Counter] = [Counter(d) for d in docs]

    @classmethod
    def build(cls, texts: list[str], **kwargs: Any) -> "BM25Index":
        return cls([tokenize(t) for t in texts], **kwargs)

    def scores(self, query: str) -> list[float]:
        """查询对所有文档的 BM25 分。与行号一一对应。"""
        q_tokens = tokenize(query)
        if not q_tokens:
            return [0.0] * self.n_docs
        # 去重：BM25 的公式本身处理词频，重复的 query 词只在 tf 里体现
        uniq = set(q_tokens)
        out: list[float] = []
        for tf in self._tf:
            s = 0.0
            d_len = sum(tf.values())
            for t in uniq:
                f = tf.get(t)
                if not f:
                    continue
                idf = math.log(1 + (self.n_docs - self.df[t] + 0.5) / (self.df[t] + 0.5))
                s += idf * f * (self.k1 + 1) / (
                    f + self.k1 * (1 - self.b + self.b * d_len / max(self.avg_len, 1e-9))
                )
            out.append(s)
        return out

    def top_n(
        self, query: str, n: int, *, allowed: set[int] | None = None
    ) -> list[tuple[int, float]]:
        """取前 n 名。allowed 给定时只看这些行（对应 doc_name 过滤）。"""
        scores = self.scores(query)
        rows = range(self.n_docs) if allowed is None else sorted(allowed)
        ranked = sorted(
            ((i, scores[i]) for i in rows if scores[i] > 0),
            key=lambda x: -x[1],
        )
        return ranked[:n]


def minmax(values: list[float]) -> list[float]:
    """归一到 [0,1]。全相同返回全 0。

    注意：`fuse()` **不用**它（原因见 fuse 的注释），保留它是给实验脚本算
    归一化对比用的。
    """
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo <= 1e-12:
        return [0.0] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def fuse(
    vector_scores: list[float],
    bm25_scores: list[float],
    alpha: float,
) -> list[float]:
    """向量保留绝对尺度，BM25 按本批最大值归一，再线性加权。alpha = 向量权重。

    为什么**不**两边都做 min-max：余弦的绝对值是有信息的（0.30 无关、
    0.70 很相关），而 min-max 会把"0.55 与 0.70"的差距拉成 0 和 1。
    实测在候选并集上做 min-max，恰好把"向量弱但关键词强"的表格块压成 0：
    C 组 kp_retrieval 0.917 → 0.856，D 组行绑定 0.75 → 0.58。
    保留余弦原值后，"0.55 的弱命中 + BM25 满分"仍然能排在"0.71 的语义命中"前面。

    BM25 必须归一：它没有上界，不同 query 之间差三个数量级很常见。
    用本批最大值相除，保证它与余弦量级相当。

    已知边界：只出现在 BM25 候选里的 chunk 没有向量分（记为 0），
    会吃点亏；但 BM25 第一名归一后是 1.0，仍能靠 (1-alpha) 那一半赢回来。
    """
    top = max(bm25_scores) if bm25_scores else 0.0
    norm_bm = [s / top if top > 0 else 0.0 for s in bm25_scores]
    return [alpha * v + (1.0 - alpha) * b for v, b in zip(vector_scores, norm_bm)]
