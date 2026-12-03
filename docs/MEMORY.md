# 记忆分层：四层结构、dreaming，以及我为什么只有两层

> 一句话：**我这个项目有上下文管理和 trace，但没有跨会话记忆。**
> 按 Anthropic 2026 年那篇的定义，**四级裁剪属于 compaction，不算 memory**。
> 这篇写清楚：四层各是什么、我卡在哪、补起来要改哪些文件。

---

## 0. 先划清一个边界：**compaction ≠ memory**

**很多人以为"我做上下文裁剪 = 我有记忆管理"。这是错的。**

**Anthropic 原文的定义**：

> **"agent memory" = knowledge that Claude gains from experience — including interactions
> with users and tasks — and that it retains **between sessions**, saved as context it can read later.**
>
> **It excludes** other ways models can learn or manage context, such as:
> - changes to their weights（训练）
> - in-context learning（单次会话内）
> - **compaction**（summaries written by Claude that replace its older turns so it can
>   continue working in a new context window）

**翻译成一句话**：

```
compaction：在一个窗口里腾地方 → 不跨会话 → 不算 memory
memory：   跨会话保留的知识   → 才叫 memory
```

**而我的四级裁剪，就是 compaction**：

```
截断工具输出 → 降级检索 → 滑窗历史 → 硬截断
↑ 全部发生在"一次请求内"，不落盘、不跨会话
```

**所以准确的表述是**：

```
我有上下文管理（compaction），有 trace（记录），
但没有"下次会话能读到的知识"（memory）。
```

---

## 1. 四层结构（逐层对照我的项目）

### ① transcripts（会话记录）

**是什么**：**一次会话的完整事件日志，可搜索。**

**Anthropic 的用法**：**dreaming 拿它当"地面真值"，用来纠正错误笔记。**

**我的对应**：

```
data/traces/*.jsonl
每轮记录：tool / 参数 / 返回 / token / stop_reason
```

**代码位置**：

```
harness/trace.py       写 JSONL
app/services/xxx.py    每轮结束 append
```

**差异**：**我的 trace 只用于"排查"，没有用于"整理"**。

**Anthropic 的 transcript 是"记忆的原材料"** —— **而我的 trace 是"日志"。**

**这个差距的关键在于**：**trace 里有没有"可复用的结论"**。

```
我的 trace：{tool: "search", args: {...}, result: "...", tokens: 4325}
             ↑ 记录"发生了什么"

如果有 dreaming，会多一份：{note: "报销单超过 5000 元要总经理审批", source: "trace_20261203_1015.jsonl"}
                           ↑ 记录"下次该怎么做"
```

### ② memory notes（记忆笔记）

**是什么**：**会话中写下的"重要观察"，一句话一条。**

**Anthropic 的关键发现**：**强模型不需要规则，需要"自由判断重要性"。**

> **给 Opus 5 规则"只记录失败" → 记忆带来的增益从 +0.234 变成负数。**

**为什么规则会帮倒忙**：

```
"只记录失败" → 模型把"这次查到了"也当成失败（因为没答对全部关键点）
             → 记了一堆噪音
而"自由判断" → 模型知道"这条规则以后有用"，才记
```

**我的对应**：**❌ 没有。**

**如果要做**，最简单的一版：

```python
# 每轮对话结束后，让模型判断"这一轮有没有值得记的"
notes = await llm.complete(
    f"""这一轮对话：
问：{question}
答：{answer}
工具调用：{tools_used}

如果这一轮暴露了"下次该怎么做"的规则，输出 1 条（20 字内）；
如果没有，输出"无"。
"""
)
```

**代价**：**每次对话多一次 LLM 调用，约 3-5 秒 + 500 token。**

**在 2 核 2G 上，这个代价不算小。**

### ③ memory representations（如 wiki）

**是什么**：**模型自己维护的"页面 + 链接"，用来在大语料里导航。**

**Anthropic 的数据**（35 万文件、4.2 亿 token 语料）：

| 配置 | 得分 |
|---|---|
| 纯 search | 53%（平的） |
| 纯 wiki（128 轮 dreaming） | 48% |
| **wiki + search** | **61%** |
| wiki + search | 每问少 20,000 token |

**为什么 wiki 有用**：

```
search 给你"第 37 页有一段讲这个"
wiki  给你"这个主题有 5 个相关页面，其中 2 个是旧版本"
       ↑ 提供的是"文档之间怎么连"，不是"哪一段最相关"
```

**为什么 wiki 有时没用**（原文也承认）：

```
如果问题的答案在单个文档里，wiki 没有增益。
如果 wiki 比原文档还大（Borges 的地图寓言），它就什么也没抽象。
```

**我的对应**：**❌ 没有，而且不该有。**

**理由**：

```
我的语料是 148 个 chunk，一屏能看完。
建 wiki 是"给一栋楼画一张和楼一样大的地图"。
```

**什么情况下该做 wiki**：**语料 > 10 万 chunk，且问题需要跨多份文档组合。**

### ④ injected context（预加载）

**是什么**：**每次会话开始时，自动注入到 System Prompt 里的那部分。**

**Anthropic 的关键警告**：

> **"Loading a note also doesn't guarantee that Claude acts on it:
> our documentation on Claude Code warns that longer instruction files reduce adherence."**

**翻译**：**注入的记忆越长，模型越不遵守。**

**所以 Claude Code 只加载 `MEMORY.md` 的前 200 行或 25KB**（当成索引，不是全文）。

**我的对应**：**✅ 有，但内容不是"记忆"。**

**我注入的是**：

```
System Prompt：
  - 角色设定（你是企业制度问答助手）
  - 引用格式约束（只写 [n]，不写页码）
  - 拒答条件（两次查不到就建单）
  - 工具调用顺序（先 search_knowledge，再 create_ticket）
```

**这些是"规则"，不是"从经验里学到的知识"。**

**真正的 injected memory 长这样**：

```
你上次（12-03）处理过一个类似问题：
用户问"报销 6000 元要多久"，正确答案是"5 个工作日审核 + 付款"。
下次遇到金额超过 5000 的报销问题，直接答"需总经理审批"。
```

**区别**：**前者是"开发者写的"，后者是"模型自己总结的"。**

---

## 2. 我的项目：四层里有两层

| 层 | 有吗 | 是什么 | 缺口 |
|---|---|---|---|
| ① transcripts | **✅** | trace JSONL | 只用于排查，没用于整理 |
| ② memory notes | **❌** | — | 无 |
| ③ wiki | **❌** | — | 148 chunk 不需要 |
| ④ injected context | **✅** | System Prompt | 是规则，不是经验 |

**再加上一条**：

```
compaction（四级裁剪）我有，但按定义不算 memory。
```

**所以最准确的一句话是**：

```
我有上下文管理（compaction）和 trace，没有跨会话记忆。
```

---

## 3. 如果要做 dreaming，具体怎么改

### 为什么叫 dreaming

**原文的解释**：

> **"As we sleep, and during quiet rest, the hippocampus replays our recent experiences.
> This is thought to gradually distill those experiences and integrate them into the neocortex."**

**翻译**：

```
海马体（快、记当下）→ 睡眠时回放 → 提炼 → 写进新皮层（慢、存知识）
```

**映射到 agent**：

```
transcripts（快、记当下）→ dreaming（离线）→ memory notes / wiki（慢、存知识）
```

### 三步实现（在 2 核 2G 上可行的版本）

#### 第一步：加一张 notes 表

```sql
CREATE TABLE memory_notes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    note          TEXT    NOT NULL,        -- 一句话规则，不超过 40 字
    source_trace  TEXT,                    -- 来自哪个 trace 文件
    embedding     BLOB,                    -- 用于去重（复用现有 BGE）
    importance    REAL    DEFAULT 0.5,     -- 模型自评（0-1）
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at  TIMESTAMP,               -- 最后一次被注入或命中
    ttl_days      INTEGER DEFAULT 90,      -- 超过就该复审
    status        TEXT    DEFAULT 'active' -- active / stale / deleted
);
```

**为什么要有 `last_used_at`**：

```
原文提到"记忆会 drift"。
如果一条笔记 90 天没被用过，它大概率已经过时。
```

#### 第二步：加一个离线脚本 `scripts/dream.py`

```python
"""离线整理 trace，生成 memory notes。"""

async def dream(trace_files: list[Path], top_k: int = 3) -> list[str]:
    # 1. 读 trace，拼成一段"对话摘要"
    summary = "\n".join(
        f"[{r['ts']}] {r['question']} → {r['answer'][:100]}"
        for f in trace_files for r in read_jsonl(f)
    )

    # 2. 让模型提炼"规则"
    raw = await llm.complete(f"""以下是一批问答记录。
请提炼出其中的"规则"——即"下次遇到同类问题该怎么做"。
只输出规则，每条不超过 40 字，最多 {top_k} 条。
如果某条只是一次性事实（比如"今天查到了 X"），不要输出。

{summary}
""")

    notes = [n.strip() for n in raw.splitlines() if n.strip()][:top_k]

    # 3. 去重（复用现有 BGE）
    for note in notes:
        vec = await embedder.embed_query(note)
        similar = await store.search_note(vec, threshold=0.9)
        if similar:
            await store.merge_note(similar[0].id, note)   # 合并，不新增
        else:
            await store.insert_note(note, vec)

    return notes
```

**关键设计**：

```
① 去重阈值 0.9（高一点，避免把不同规则合并）
② 每条不超过 40 字（对应"记忆要小"）
③ 只提炼"规则"，不提炼"事实"（对应 Pokemon 那个教训）
```

#### 第三步：注入（这一步最容易做错）

```python
# harness/context.py 里，组装 System Prompt 时
notes = await store.top_notes(k=5)   # 最多 5 条

system_prompt = f"""{BASE_PROMPT}

以下是从历史经验中总结的规则（最多 5 条，仅供参考）：
{chr(10).join(f"- {n.note}" for n in notes)}
"""
```

**三个硬约束**：

```
① k ≤ 5
   原文：指令越长，模型越不遵守。5 条是经验值。

② 每条 ≤ 40 字
   太长会稀释注意力。

③ 放在 System Prompt 的**最后**
   放前面会被角色设定盖住。
```

### 代价估算

| 项 | 成本 |
|---|---|
| **离线 dreaming** | **每 10 个 trace 跑一次，约 1 次 LLM 调用（3000 token）** |
| **注入** | **每轮 +5 条 × 40 字 ≈ +200 token** |
| **BGE 编码笔记** | **每轮对话 +1 次编码（约 50ms）** |
| **总增量** | **每轮 +200 token，约 +2%** |

**在 2 核 2G 上，这个代价可以接受。**

---

## 4. 面试追问链（Q1-Q6）

### Q1：你的 agent 有记忆吗？

```
准确说没有跨会话记忆。

我有的：trace JSONL（Anthropic 那篇的第一层）、System Prompt 注入（第四层）、
SQLite 保留最近 10 轮。

而四级裁剪属于 compaction，按那篇的定义不算 memory。
```

**这句话的价值**：**主动划清边界，而不是含糊承认"有"**。

### Q2：为什么不做？

```
优先级问题。
我做四级裁剪是因为"上下文超限"是每天都会发生的；
做 dreaming 是因为"跨会话学习"，而我的 demo 里跨会话场景很少。
如果现在做，投入产出比不高。

但我读过那篇，知道该怎么做：离线读 trace、提炼规则、去重后注入。
```

### Q3：为什么不做 wiki？

```
wiki 是为"大规模语料 + 多轮探索"设计的。
那篇里 wiki 有用，是因为语料是 35 万文件、4.2 亿 token。
我的语料是 148 个 chunk，一屏能看完，建 wiki 是过度设计。
```

### Q4：那篇最反直觉的一点是什么？

```
"记忆要小"。

直觉是记得越多越好，但 Pokemon 实验里：
写了 413 个文件、97 万字符的模型，只拿 1 个徽章；
写 10 个文件、4.3 万字符的，拿 4 个。

因为游戏状态一直在变，记的细节很快就过时，反而拖累决策。
原文的原话是"屏幕上能读到的（钱、位置）别记，只有自己推出来的（策略、规则）才记"。
```

### Q5：dreaming 和 RAG 有什么区别？

```
RAG 检索的是"外部文档"，文档是别人写的。
dreaming 整理的是"自己的经历"，笔记是自己写的。

RAG 解决"知识不在模型里"，
dreaming 解决"经验没有被沉淀"。

一个是"查资料"，一个是"写日记"。
```

### Q6：如果让你现在加记忆，第一步做什么？

```
加一张 memory_notes 表，然后写一个离线的 dream.py。

不先改线上，因为：
① 线上有 5 个公司可能回我，不能挂
② dreaming 是纯离线脚本，不影响现有链路
③ 先在本地跑 10 个 trace，看提炼出来的规则质量如何

如果规则质量差（比如全是"今天查到了 X"这种一次性事实），那就是 prompt 的问题，不是架构问题。
```

---

## 5. 简历 bullet（如果要写）

**现在简历上没有这条**（因为还没做）。

**如果做了，可以这样写**：

```
· 记忆分层（参考 Anthropic 四层结构）：已实现 transcripts（trace JSONL）
  与 injected context（System Prompt），中间两层（memory notes / wiki）未做；
  四级裁剪属 compaction，不计入 memory。
```

**或者更短的**：

```
· 明确区分 compaction 与 memory：四级裁剪是上下文管理，跨会话记忆未实现
```

**第二种写法更好**，**因为**：

```
① 它不假装"我做了一半"
② 它证明你"知道这两件事的区别"
③ 而"知道区别"本身就是一种能力
```

---

## 6. 原文的五个数字（背下来）

| 数字 | 含义 |
|---|---|
| **413 / 10** | Pokémon 里两个模型写的文件数（多 ≠ 好） |
| **1 / 4** | 对应的徽章数（少的赢了） |
| **0.234** | "只记录失败"这个规则让 Opus 5 的增益变成 −0.234 |
| **53% → 61%** | wiki + search 比纯 search 高 8 个点（35 万文件语料） |
| **20,000** | wiki + search 每问省的 token 数 |

**这五个数字，任何一个被问到，你都能展开讲一个故事。**

---

## 7. 一句话总结（可直接背）

```
Anthropic 那篇把 agent 记忆拆成四层：
transcripts、memory notes、wiki、injected context，
中间用一个叫 dreaming 的离线过程连接。

我在第一层（trace）和第四层（System Prompt），中间两层没做。
而且它明确说"上下文压缩不算记忆"——所以我做的四级裁剪，不叫有记忆。

那篇最反直觉的是"记忆要小"：
Pokemon 里写 413 个文件只拿 1 个徽章，写 10 个文件的拿 4 个。
因为屏幕上能读到的别记，只有自己推出来的策略才值钱。

如果我要补，第一步是加 memory_notes 表 + 离线 dream.py，
注入控制在 5 条以内——因为原文说指令越长，模型越不遵守。
```
