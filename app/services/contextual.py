"""app/services/contextual.py — 索引期补语境（Contextual Retrieval）。

## 它解决什么

先把块切出来再编码，块就丢了"自己在全文里的位置"：
第 4 页写"其人口超过 385 万"，这个"其"在向量里没有"柏林"。

做法（Anthropic 2024-09）：入库前让 LLM 拿全文当背景，给每个块写一句
"这块在文档里处于什么位置、在说什么"，拼在块前面再 embed。
官方口径：检索失败率 −35%；再加一层 BM25 到 −49%；再加 rerank 到 −67%。

## 为什么必须带缓存

88 个 chunk 全量生成约 1-2 分钟、几毛钱。但做 A/B 要反复重建索引，
没缓存就把同一批调用重打 N 遍；而且 LLM 输出不稳定，缓存也让实验可复现。

缓存键 = sha256(doc_id + chunk 原文)。只改块、不改缓存，重建就是零调用。

## 不做什么

- 不改分块边界：只给已有块加前缀，块数、页码、chunk_index 全不变，
  这样它和"表格结构化 / 混合检索"的改动完全正交，A/B 才干净。
- 不把前缀当成回答依据：前缀只是检索用的"出身说明"，正文仍是原文。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any, Protocol

PROMPT = """你是文档检索优化助手。

下面是一份文档的全文，以及其中一个片段。请用**一句不超过 40 字的中文**，
说明这个片段在文档中的位置和作用，把其中的指代（"上述""其""该表"等）
补成具体对象，便于检索时判断它讲的是什么。

硬性要求：
1. 只输出这一句话，不要解释、不要引号、不要编号；
2. 只能用文档里已有的信息，**不要编造**任何数字、条款或结论；
3. 不要说"本片段""这段文字"这类空话。

<document>
{document}
</document>

<chunk>
{chunk}
</chunk>"""


class SupportsChat(Protocol):
    async def chat(self, messages: list[dict[str, Any]], tools: Any = None) -> Any: ...


def _key(doc_id: str, chunk: str) -> str:
    h = hashlib.sha256()
    h.update(doc_id.encode("utf-8"))
    h.update(b"\x00")
    h.update(chunk.encode("utf-8"))
    return h.hexdigest()[:16]


class Contextualizer:
    """给 chunk 生成"出身说明"。

    并发用信号量压到 4：deepseek 的免费/低档额度对突发并发很敏感，
    4 并发实测 88 条约 40-60 秒，再高会撞 429。
    """

    def __init__(
        self,
        llm: SupportsChat,
        *,
        cache_dir: Path | str,
        max_doc_chars: int = 8000,
        concurrency: int = 4,
    ) -> None:
        self.llm = llm
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_doc_chars = max_doc_chars
        self._sem = asyncio.Semaphore(concurrency)
        # 统计：cache_hit / generated / failed
        self.stats = {"cache_hit": 0, "generated": 0, "failed": 0}

    def _cache_path(self, doc_id: str, chunk: str) -> Path:
        return self.cache_dir / f"{_key(doc_id, chunk)}.txt"

    async def prefix_for(self, doc_id: str, doc_text: str, chunk: str) -> str:
        """返回这一块的语境前缀（失败时返回空串，绝不阻断入库）。"""
        path = self._cache_path(doc_id, chunk)
        if path.exists():
            self.stats["cache_hit"] += 1
            return path.read_text(encoding="utf-8").strip()

        async with self._sem:
            # 双重检查：同一块被并发请求时只调一次
            if path.exists():
                self.stats["cache_hit"] += 1
                return path.read_text(encoding="utf-8").strip()
            try:
                resp = await self.llm.chat([
                    {
                        "role": "user",
                        "content": PROMPT.format(
                            document=doc_text[: self.max_doc_chars], chunk=chunk
                        ),
                    }
                ])
                raw = (getattr(resp, "content", "") or "").strip()
                prefix = self._clean(raw)
            except Exception:  # noqa: BLE001 - 补语境是增强项，失败就退回原文
                self.stats["failed"] += 1
                return ""

        path.write_text(prefix, encoding="utf-8")
        self.stats["generated"] += 1
        return prefix

    @staticmethod
    def _clean(raw: str) -> str:
        """只留一句话：去引号/编号/换行，超过 60 字截断（防止模型写小作文）。"""
        text = raw.splitlines()[0].strip() if raw else ""
        text = re.sub(r"^[\s\-*#>0-9.、）)]+", "", text).strip()
        text = text.strip("“”\"'` ")
        return text[:60]

    async def enrich(
        self, doc_id: str, doc_text: str, chunks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """原地给每个 chunk 加前缀，返回同一个列表（便于链式调用）。

        前缀与原文之间用换行分隔：
        `本段规定 P6 职级一线城市的住宿标准\\n| 职级 | … |`
        """
        prefixes = await asyncio.gather(
            *(self.prefix_for(doc_id, doc_text, c.get("text", "")) for c in chunks)
        )
        for c, p in zip(chunks, prefixes):
            if p:
                c["text"] = f"{p}\n{c['text']}"
                c["contextual"] = p     # 留痕：方便排查"这条为什么排前面"
        return chunks
