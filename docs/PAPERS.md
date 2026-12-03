# 论文速查：项目里引用的 5 篇，每篇都能被追问

> 用途：面试前 30 分钟扫一遍。
> 判定标准：**能不能用一句话说清"它解决了什么"，再用一句话说清"我在项目里怎么用的"**。
> 只写了真读过的。没读的不往里写。

---

## 0. 五篇一览

| # | 论文 | 年份 | 一句话 | 我在哪用过 |
|---|---|---|---|---|
| 1 | **ReAct** | ICLR 2023 | 让模型"边想边做"，而不是"想完再做" | `harness/loop.py` 主循环 |
| 2 | **RAG** | NeurIPS 2020 | 把外部文档当"可检索的记忆"，补模型的知识盲区 | 整个检索链路 |
| 3 | **BGE** | BAAI 2023 | 中文 embedding 的强基线，且明确"query 和 passage 要分开处理" | `app/infra/embedding.py` |
| 4 | **Self-RAG** | ICLR 2024 | 让模型自己判断"该不该检索、检索得对不对" | **读过，未采用** |
| 5 | **The components of agent memory** | Anthropic 2026 | 把 agent 记忆拆成四层，并提出"dreaming"做离线整理 | **部分采用**（第 1、4 层） |

---

## 1. ReAct (Yao et al., ICLR 2023)

### 一句话

> **让模型交替输出「思考」和「行动」，每行动一次就观察一次环境反馈，再决定下一步。**

### 核心贡献（三条）

**① 把 CoT 从"纯推理"扩展到"推理 + 行动"**

```
CoT：  问题 → 想 → 想 → 想 → 答案
ReAct：问题 → 想 → 调工具 → 看结果 → 想 → 调工具 → 看结果 → 答案
```

**② Thought 是"可解释的中间态"**

**论文里的例子**：

```
Thought: 我需要先查 2022 年世界杯冠军是谁
Action:  search("2022 World Cup winner")
Observation: Argentina
Thought: 再查梅西是否在该队
Action:  search("Messi Argentina 2022")
Observation: yes
Answer: Argentina, and Messi was on the team
```

**③ 在 4 个任务上验证**：HotpotQA（多跳问答）、FEVER（事实核查）、ALFWorld（文本游戏）、WebShop（网页购物）

### 我的项目怎么用

**`harness/loop.py` 的主循环就是这个范式**，但有两处改造：

```
① 「思考」不显式输出
   论文里 Thought 是打印出来的文本；我的实现让模型隐式思考
   （不强制输出 Thought 字段，减少 token 消耗和格式错误）
   内核只负责「工具调度 + 状态管理」，思考交给模型

② 加了 stop_reason 六态
   论文没有"什么时候停"的规范；我把它分成：
   answered / ticket_created / max_rounds / budget_exhausted / loop_detected / interrupted
```

**为什么第二点重要**：

> **不同的"停"对应不同的业务含义**：
> - `answered` 是成功
> - `ticket_created` 也是成功（转人工）
> - `max_rounds` / `budget_exhausted` 是"能力边界"
> - `loop_detected` 是"模型卡住了"
> - `interrupted` 是"用户关页面了"
>
> **把它们混成一个 "done"，就没法统计"失败率"了。**

### 面试追问

**Q1：ReAct 和 CoT 的区别？**

```
CoT 只有推理，没有行动。它适合"知识在模型内部"的任务（数学、逻辑）。
ReAct 有行动和观察，适合"知识在外部"的任务（查资料、调 API）。
我的项目是后者：答案在 PDF 里，必须检索。
```

**Q2：ReAct 最大的问题是什么？**

```
两个：
一是会绕圈——反复调同一个工具，论文里没给终止条件；
二是 Thought 会污染上下文，轮数一多就超窗口。
我的对策分别是「动作指纹熔断」和「四级裁剪」。
```

**Q3：为什么不直接用 LangChain 的 ReAct Agent？**

```
因为我要控制终止语义。LangChain 的 AgentExecutor 只有一个 max_iterations，
我需要区分"轮数超了"和"预算超了"和"卡住了"——这三种失败对应的修法完全不同。
```

---

## 2. RAG (Lewis et al., NeurIPS 2020)

### 一句话

> **把"知识"从模型权重里拆出来，放进可检索的外部文档，让模型"查着答"而不是"背着答"。**

### 核心贡献（三条）

**① 提出"参数化记忆 + 非参数化记忆"的二分**

```
参数化记忆（parametric）  = 模型权重，训练时写死，改不了
非参数化记忆（non-parametric） = 外部文档库，随时可改
RAG = 把两者结合
```

**② 两个组件 + 联合训练**

```
retriever：DPR（Dense Passage Retriever），把问题编码成向量，找 top-k 文档
generator：BART，把「问题 + 检索到的文档」拼起来生成答案
关键：两者是联合训练的，不是先训 retriever 再训 generator
```

**③ 在开放域问答上刷新 SOTA**（NQ、TriviaQA、WebQuestions、CuratedTREC）

### 我的项目怎么用

**整个检索链路都是 RAG 范式**，但我做了三处偏离：

```
① retriever 用 BGE 而不是 DPR
   DPR 是英文的；我用 bge-small-zh-v1.5（中文，512 维）

② 没做联合训练
   论文的 retriever 和 generator 是一起训的；我用现成模型，不训练
   代价：召回率不如论文，所以我在应用层补了「引用溯源」和「建单转人工」

③ 加了「拒答」这个论文里没有的动作
   论文假设"总能检索到点什么"；我的场景里，制度文档没写的事很常见
   所以设计了「两次查不到 → 建单转人工」
```

**为什么第 ③ 点最重要**：

> **RAG 论文的隐含前提是"答案在库里"。**
> **而真实业务里，用户问的 30% 问题，库里根本没有。**
> **这时候模型会"硬编"——这才是 RAG 落地最大的坑，论文没讲。**

### 面试追问

**Q1：RAG 和微调怎么选？**

```
知识会变 → RAG（改文档就行，不用重训）
知识固定但要风格 → 微调
我的场景是"公司制度"，会改，所以选 RAG。
```

**Q2：RAG 的召回率上不去怎么办？**

```
按顺序排查三层：
① 切分：chunk 太大（稀释语义）或太小（丢上下文）→ 我看过 trace_chunking，发现 overlap 参数空转
② 嵌入：模型是否适合中文 → 我换过 BGE，比默认的 all-MiniLM 好
③ 重排：召回对了但排序错了 → 我加了 cross-encoder，但实测 148 片段下增益为 0
```

**Q3：你怎么知道召回率是多少？**

```
181 条评估集，每条标了 expected_sources（精确到 chunk）。
Recall@5 = 正确 chunk 出现在 top-5 的比例。
完整版 148 片段下是 91.9%。
```

---

## 3. BGE (BAAI, 2023)

### 一句话

> **中文/多语言 embedding 的强基线，核心贡献是"训练方法"和"query/passage 非对称处理"这两件事。**

### 核心贡献（三条）

**① C-Pack：一套完整的中文 embedding 训练资源**

```
包括：100M 中文语料、多个规模的模型、训练代码、评测基准 C-MTEB
```

**② 训练方法：retroMAE 预训练 + 对比学习微调**

```
retroMAE：先把文本 mask 一半，让模型根据剩下的一半重建原文（学到"理解"）
对比学习：让"问题-答案"对在向量空间靠近，"问题-无关文本"远离
```

**③ 非对称检索（最关键的一条工程细节）**

```
query 侧：加 instruction（"为这个句子生成表示以用于检索相关文章："）
passage 侧：不加 instruction

为什么：query 短且是问句，passage 长且是陈述句，两者分布不同
加 instruction 是"告诉模型这是查询"，提高匹配精度
```

### 我的项目怎么用

**`app/infra/embedding.py` 直接用 `bge-small-zh-v1.5`**，**并且严格区分两种编码**：

```python
# query 侧：加 instruction
embed_query(text)  → "为这个句子生成表示以用于检索相关文章：" + text

# passage 侧：不加
embed_passages(texts) → texts 原样编码
```

**为什么这个细节重要**：

> **如果两侧都用同一个方法编码，召回率会掉 2-4 个点。**
> **这是 BGE 论文里明确要求的，但很多人接 SDK 时忽略了。**

### 面试追问

**Q1：为什么选 bge-small 而不是 bge-large？**

```
small 是 512 维，large 是 1024 维。
我的服务器是 2 核 2G，large 的编码速度慢 3 倍，内存多 600MB。
实测 small 在 148 片段上 Recall@5 已经 91.9%，够用。
```

**Q2：BGE 和 OpenAI 的 text-embedding-3 比呢？**

```
text-embedding-3 英文更强，但中文在制度文档这种领域词多的场景，BGE 不差。
而且 BGE 本地跑，不花钱、不联网、不受限流影响。
```

**Q3：非对称检索是什么意思？**

```
query 和 passage 用不同的编码方式。
query 加 instruction，passage 不加。
如果搞反了（或者都不加），召回率会掉。
```

---

## 4. Self-RAG (Asai et al., ICLR 2024) —— **读过，未采用**

### 一句话

> **让模型自己决定"要不要检索"，以及"检索回来的东西该不该信"，而不是每次都无脑检索。**

### 核心贡献（三条）

**① 四个 reflection token**

```
[Retrieve]  要不要检索？（不是所有问题都需要查库）
[IsRel]     检索到的段落相关吗？
[IsSup]     答案有段落支持吗？
[IsUse]     这个答案对用户有用吗？
```

**② 模型输出这些 token，而不是输出自然语言**

```
好处：可以程序化判断（token 出现 = yes）
坏处：要专门训练一个 critic 模型
```

**③ 自适应检索**：简单问题不检索，复杂问题检索，省 token

### 为什么我**没有采用**

**三个理由**：

```
① 需要额外训练一个 critic 模型
   论文的方法是在 Llama2-7B 上微调出四类 token 的输出能力
   我没有算力和标注数据做这件事

② 我的场景里"要不要检索"这个判断，价值不大
   制度问答，99% 的问题都该检索
   只有"你好""谢谢"这类不需要——而这个用规则就能过滤

③ 我的 2 核 2G 服务器，多一次模型推理就是多 3 秒
```

**但我从它那里借了一个东西**：

```
[IsRel] 这个思路 → 我的「引用准确率」指标
判断"答案引用的那块文本，真的支持这个答案吗"
```

### 面试追问

**Q1：为什么不用 Self-RAG？**

```
三个原因：需要训 critic 模型（我没算力）、我的场景检索判断价值不大（99% 该检索）、
多一次推理在 2 核 2G 上就是多 3 秒。
但我借了它的 [IsRel] 思路，做成了「引用准确率」这个指标。
```

**Q2：那你怎么判断"该不该检索"？**

```
用规则，不用模型：
长度 < 6 且不含疑问词 → 不检索
包含"你好""谢谢""在吗" → 不检索
其余 → 都检索
覆盖了 99% 的情况，成本是 0。
```

---

## 5. The components of agent memory (Anthropic, 2026) —— **部分采用**

### 一句话

> **把 agent 记忆拆成四层，并提出"dreaming"（离线整理）作为层与层之间的连接机制。**

### 四层结构

```
④ injected context      每次会话预加载（System Prompt）
③ memory representations 如 wiki（Claude 自己维护的页面 + 链接）
② memory notes          会话中写下的"重要观察"
① transcripts           可搜索的事件日志（完整会话记录）

    dreaming = 离线读 ①，纠正 ②、生成 ③、挑一些提升到 ④
    名字来自「睡眠时海马体回放记忆、整合进新皮层」
```

### 五个结论（都能在面试里用）

**① 记忆是"预测"**

> **写下一个规则，就等于预测"这个模式以后还有用"。**

**② 强模型不需要硬规则，需要"自由判断重要性"**

**实验**：给 Opus 5 规则"只记录失败" → **记忆带来的性能增益从 +0.234 变成负数**；**给自由判断 → 增益最大**。

**③ 记忆要"小"，不要"全"**

**Pokémon 实测（约 1 万步时）**：

| 模型 | 文件数 | 字符数 | 徽章 |
|---|---|---|---|
| Sonnet 3.7（什么都记） | 413 | 977,930 | 1 |
| Fable 5（只记策略） | 10 | 43,406 | 4 |

**原因**：**"屏幕上能读到的（钱、位置）别记，只有自己推出来的（策略、规则）才记。"**

**④ dreaming 能纠正错误记忆**

**Mt. Moon 案例**：

```
错误笔记："PokéCenter 在东边"
→ 走进死循环，掉下悬崖 3 次，最后放弃

dreaming 对照 transcript 发现错误 → 改写笔记
→ 直接走进正确入口，到达下一座城
```

**⑤ wiki + search > 只用 search**

**35 万文件、4.2 亿 token 语料上**：

| 配置 | 得分 |
|---|---|
| 纯 search | **53%**（平的） |
| 纯 wiki（128 轮 dreaming） | 48% |
| **wiki + search** | **61%** |
| wiki + search（省 token） | 每问少 **20,000 token** |

**为什么**：**wiki 提供的是"文档之间怎么连"，search 只能"定位到某一段"。**

### 我的项目在哪两层

| 层 | 有没有 | 是什么 |
|---|---|---|
| ① transcripts | **✅ 有** | trace JSONL（每轮 tool/参数/返回/token/stop_reason） |
| ② memory notes | **❌ 没有** | — |
| ③ wiki | **❌ 没有** | — |
| ④ injected context | **✅ 有** | System Prompt |

**而且**：**我做的"四级裁剪"，按这篇的定义属于 compaction，不算 agent memory。**

**原文**：

> **"It excludes ... compaction (summaries written by Claude that replace its older turns so it can continue working in a new context window)."**

**所以准确的表述是**：

```
我有上下文管理和 trace，没有跨会话记忆。
```

### 如果要做 dreaming，具体怎么做

**三步**：

```
① 加一张 memory_notes 表（SQLite）
   字段：id / session_id / note / source_trace_id / created_at / last_used_at / ttl

② 加一个离线脚本 scripts/dream.py
   输入：最近 N 个 trace 文件
   过程：让模型读 trace，输出 0-3 条"规则笔记"
   去重：和已有 notes 做向量相似度比对，相似度 > 0.9 就合并
   纠错：对照 trace 检查旧笔记是否还成立，不成立就标记 stale

③ 在 System Prompt 里注入 top-k notes
   k 不超过 5，每条不超过 40 字（对应"记忆要小"）
```

**注意**：**第 ③ 步有一篇原文的警告**：

> **"Loading a note also doesn't guarantee that Claude acts on it: our documentation on Claude Code warns that longer instruction files reduce adherence."**

**翻译**：**注入的记忆越长，模型越不遵守。**

**所以 Claude Code 只加载 `MEMORY.md` 的前 200 行或 25KB。**

### 面试追问

**Q1：你的 agent 有记忆吗？**

```
准确说没有跨会话记忆。
我有的：trace JSONL（Anthropic 那篇里的第一层 transcripts）、
System Prompt 注入（第四层 injected context）、
以及 SQLite 保留最近 10 轮会话。
而四级裁剪属于 compaction，按那篇的定义不算 memory。
```

**Q2：那你打算怎么补？**

```
按那篇的路径，下一步是 dreaming：
离线读 trace，让模型提炼"这次踩的坑该变成什么规则"，写进 memory_notes 表，
去重后注入 System Prompt。
但注入量要控制在 5 条以内，因为原文说"指令越长，模型越不遵守"。
```

**Q3：为什么不做 wiki（第三层）？**

```
wiki 是为"大规模语料 + 多轮探索"设计的。
那个例子里是 35 万文件、4.2 亿 token。
我的语料是 148 个 chunk，一屏就能看完，建 wiki 是过度设计。
```

**Q4：这篇最反直觉的一点是什么？**

```
"记忆要小"。
直觉上觉得记得越多越好；但 Pokemon 那个实验里，
写了 413 个文件的模型只拿 1 个徽章，写 10 个文件的拿了 4 个。
因为游戏状态一直在变，记的细节很快就过时，反而拖累决策。
```

---

## 6. 一句话总结（面试时可以整段背）

```
我的项目引用了三篇论文、一篇工程文章，还读过一篇没用。

ReAct 给了主循环的范式——想一步、做一步、看一步。我改了两处：
思考不显式输出（省 token），以及把"停"分成六种 stop_reason（因为不同停法对应不同业务含义）。

RAG 给了"参数化记忆 + 非参数化记忆"的二分。但论文假设答案都在库里，
我的场景里 30% 的问题库里没有，所以补了"两次查不到建单转人工"。

BGE 给了中文 embedding 的基线。最关键的一条是 query 和 passage 要分开编码，
query 加 instruction、passage 不加。很多人接 SDK 时忽略这个，召回率会掉 2 到 4 个点。

读过 Self-RAG，没用。因为它要额外训一个 critic 模型，我没算力；
而且我的场景 99% 的问题都该检索，那个自适应判断价值不大。
但我借了它的 [IsRel] 思路，做成"引用准确率"这个指标。

还读了 Anthropic 今年那篇记忆分层。它把记忆拆成四层，
我在第一层（trace）和第四层（System Prompt），中间两层没做。
而且它明确说"上下文压缩不算记忆"——所以我做的四级裁剪，不叫有记忆。
下一步是 dreaming：离线读 trace，把踩过的坑写成规则。
```
