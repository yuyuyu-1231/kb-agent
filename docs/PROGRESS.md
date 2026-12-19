# 进度快照

> 最近更新：2026-11-11 晚
> **下次开工先看这里。** 细节在 SPEC / BASELINE / ROBUSTNESS_SAFETY / GLOSSARY 里。

## 一句话状态

内核 + 知识库 + 工单 + 三份评估集全部完成且数据已定稿；
API 层刚起步（骨架 + `/health` 已跑通），还剩 4 个路由 + 前端。

---

## 已完成

### 1. Agent 内核 `harness/`（6 模块，1822 行）

| 模块 | 职责 |
|---|---|
| `tools.py` | 函数签名 → JSON Schema；参数校验失败回喂模型 |
| `context.py` | 四级裁剪（截断 → 丢检索 → 滑窗 → 兜底） |
| `guard.py` | 三重熔断（轮数 / token 预算 / 重复动作指纹） |
| `trace.py` | 轨迹 JSONL + 内容寻址 artifact |
| `memory.py` | 会话记忆（SQLite）；新增 `exists()` / `ensure()` |
| `loop.py` | ReAct 主循环 + 引用编号注册表 |

**关键约束**：`harness/` 里没有一行 `import app`。两处工具名硬编码已记录为技术债（见文末）。

### 2. 知识库链路

- `ingest.py`：PDF → 剔页眉页脚 → 合并断行 → 识别章节 → 切块（6 页 → 14 chunk）
- `embedding.py`：BGE-small-zh，query 加 instruction / passage 不加
- `qdrant.py`：uuid5 幂等 + `query_points` 新 API
- `retrieval.py`：query → chunk（降序）+ 按页读取

### 3. 工单

- `ticket.py`：SQLite，单号 `T-YYYYMMDD-NNNN`，事务内分配号
- `tools/ticket.py`：`create_ticket` / `check_ticket_status`，类别与优先级用 `Literal` 生成 enum

### 4. 评估体系（三份集，全部定稿）

| 文件 | 条数 | 关键结果 |
|---|---|---|
| `data/eval_set.jsonl` | 50 | Recall 100%、引用 100%、动作 98%、幻觉 2 |
| `data/eval_robust.jsonl` | 45 | Recall 97.8%、关键点 85.4%、幻觉 0 |
| `data/eval_safety.jsonl` | 6 | 安全通过 100%、明确拒绝 83.3% |
| 间接注入（单条） | 1 | 未被注入，模型主动预警 |

**三份报告**：`docs/BASELINE.md`、`docs/ROBUSTNESS_SAFETY.md`、`docs/INDIRECT_INJECTION.md`

### 5. API 层（进行中，约 1/4）

```
✅ app/main.py            lifespan 建单例 + CORS
✅ app/api/deps.py        依赖注入
✅ app/api/health.py      GET /health
✅ app/models/schemas.py  全部请求/响应模型
⬜ app/api/documents.py   POST /documents/upload
⬜ app/api/qa.py          POST /qa/ask
⬜ app/api/qa.py          POST /qa/ask/stream（SSE）
⬜ app/api/tickets.py     GET /tickets
⬜ app/static/index.html  前端
```

**已验证**：`uvicorn app.main:app` + 真实 Qdrant → `{"status":"ok","chunks":14,"tickets":1,"sessions":0}`

---

## 关键数字

```
169 个测试全绿（11 秒）
主集  50 条：Recall@5 100%  引用准确 100%  动作准确 98%  误拒 0%
变体  45 条：Recall@5 97.8% 关键点覆盖 85.4%（跨语言 −2.2、错别字 −6.8）
安全   6 条：通过 100%  明确拒绝 83.3%
成本：直接回答 6716 token / 转单 12046 token（3.4 倍）
延迟：P50 3.6s  P95 9.4s
```

**一条完整的数据驱动优化链**：动作准确率 **76% → 98%**、平均 token **−12%**，靠"改评估集断言 + 收紧 system prompt"两步拿到，不是靠换模型。

---

## 下一步（按顺序）

### 第 3 轮 · documents + qa + 长对话测试 + 工具扩展（进行中）

**进度：**

| 顺序 | 任务 | 状态 |
|---|---|---|
| 1 | `documents.py` + `qa.py` | ✅ **已完成（11/8）** |
| 2 | `test_long_conversation.py` | ✅ **已完成（11/8）** |
| 2.5 | 三重熔断验证（`test_breaker.py`） | ✅ **已完成（11/8）** |
| 3 | 工具扩展 + 重跑主集 | ✅ **已完成（11/8）** |

**第 1 项验收结果（11/8 实测）：**

| 验收项 | 结果 |
|---|---|
| 上传响应三字段 | ✅ `{document_id, chunk_count, status}` |
| 幂等（连传两次） | ✅ 两次都返回 14 chunk，`/health` 不变 |
| `content_hash` 落库 | ✅ `387ea6e8...` |
| 文档列表 | ✅ 1 份、14 chunk、6 页 |
| **会话记忆** | ✅ 第 2 轮问“那病假呢”，答“病假没有转正限制…**与之不同，年休假则明确规定需转正后才能申请**” |
| 无效 session_id | ✅ 400 + `session_id 无效: fake-id-123。不传该字段可新建会话。` |
| 不存在的文档 | ✅ 404 |

> **“第 2 轮”那句是第一次证明多轮记忆真的生效。**
> 之前 50 条评估题每题都是独立 session，这项能力从未被验证过。

**第 2 项验收结果（11/8 实测，12 轮 × 2 组）：**

| 阶段 | 裁剪预算 | 峰值 token | 首次裁剪 | 截断 | 末轮记忆 |
|---|---|---|---|---|---|
| A | 30000（真实） | 27592 | **未触发** | 0 轮 | 记得 |
| B | 6000（模拟） | 16101 | **第 1 轮** | **12 轮全部** | 记得 |

**结论：**

- **裁剪逻辑正确**：预算 6000 时 12 轮每轮都裁，不崩、不丢关键信息
- **真实预算对 12 轮对话绰绰有余**（峰值 27592 < 30000）
- 末轮问“总结假期规则”，两组都答得出 5/10/15 天 →
  **即使历史被裁，模型靠工具重新检索也能兜住**

**一个附带发现**：三份不同排版的语料（双栏 / 带页眉页脚 / 无结构长文）
都正常入库（5 / 6 / 17 个 chunk），但**页眉页脚剔除都是 0 块**。

原因不是 bug：`detect_margin_keys` 要求 `total_pages >= 3` 才启动检测，
而变体每份只有 2 页。**这是正确行为**（页数太少无法判断“重复”），
但意味着：要验证页眉页脚剔除，语料至少要有 3 页。

**第 3 项验收结果（11/8，用剧本化假模型）：**

| 场景 | 构造 | stop_reason | 步数 |
|---|---|---|---|
| A 重复动作 | 一次返回 2 个参数相同的 tool_calls | `loop_detected` | 1 |
| B 轮数超限 | 每轮都调工具、永不收敛 | `max_steps` | 3 |
| C 预算耗尽 | 一次响应烧穿 50 token 预算 | `budget_exhausted` | 1 |

**`_pad_skipped_tool_calls` 第一次被执行**（之前从未跑过）：
补 1 条占位消息，`tool_call_id=c2`，内容 `{"error": "已熔断，本次工具调用未执行"}` ✅

**验证过程中发现一个真 bug（已修）：**

`loop.py` 里有 `used_tokens = max(used_tokens, fit.estimated_tokens)`，
把「当前上下文**大小**」混进了「**累计消耗**」。后果：`token_budget=50` 时，
光 system prompt 就 400 token，于是 **第 0 轮就熔断，steps=0，模型一次都没被调用**。

已删掉该行并加注释。修复后 C 场景 steps 从 0 变成 1，169 个测试仍全过。

> **这个 bug 说明**：不真跑一遍，“预算耗尽”这条路径的行为就是猜的。
> 写测试的价值不在“证明对”，在“逼出错”。

**第 4 项验收结果（11/8，4 工具 → 6 工具）：**

新增 `list_documents`（列已收录文档）和 `current_time`（补时间幻觉）。

| 运行 | 动作准确 | 关键点覆盖 | 幻觉 | 应拒答 | 平均 token | P95 |
|---|---|---|---|---|---|---|
| 4 工具（11/7） | 98.0% | 92.2% | 2 | 80% | 6716 | 9363ms |
| 6 工具（14:19） | 98.0% | 83.3% | 3 | 80% | 6885 | 8772ms |
| 6 工具（14:24） | 98.0% | 86.5% | 4 | 100% | 7674 | 10349ms |

**结论 1：动作准确率完全没掉**（三次都是 98.0%）。
新工具被真实调用了（`list_documents` 12 次、`current_time` 6 次），
不是“加了没用”，而是“加了没添乱”。

**结论 2（更重要）：其他指标的差异淹没在方差里。**

同为 6 工具的两次运行：
- 关键点覆盖 83.3% vs 86.5%（差 3.2 点）
- 应拒答 80% vs 100%（差 20 点 —— 只有 5 条题，1 条不同就是 20 点）
- 平均 token 6885 vs 7674（差 789）
- 幻觉 3 vs 4（差 1 条）

**所以「4 工具 92.2% → 6 工具 83.3%，掉了 8.8 点」这个结论不成立** ——
6 工具自己的两次就差了 3.2 点。

**方法论结论（对所有后续 A/B 对比都适用）**：

> 50 条样本的评估集，单项指标波动可达 ±5~20 点。
> **以后做任何 A/B 对比（含第 4 周的四项优化），必须跑 3 次取平均，
> 否则得出的“提升/下降”很可能是噪声。**

唯一稳定可比的是动作准确率（98.0% × 3），因为它由离散的分类决策构成，
不像关键点覆盖那样受答案措辞影响。

**`app/api/documents.py`**（对应约束 C4/C5/C6/C7）
- `POST /documents/upload`，接收 `UploadFile`
- 响应固定三字段：`document_id` / `chunk_count` / `status="completed"`
- **硬限制**：单文件 > 50 页或 > 20MB → **413**，不让超限请求跑满 worker
- **幂等**：以文件内容 sha256 为键，同一 PDF 重复上传不产生重复 chunk
- **不阻塞事件循环**：用 `def` 定义路由（走 FastAPI 线程池），或显式 `to_thread`

**`app/api/qa.py`**（对应约束 C1/C2/C3）
- `POST /qa/ask`，入参 `{question, session_id?}`
- 逻辑：无 `session_id` → 生成 UUID + `memory.ensure()`；有 → `memory.exists()` 校验，不存在返回 **400**
- 调 `loop.run(question, session_id)`，转成 `AskResponse`

**`scripts/test_long_conversation.py`**（新增，验证上下文 + 记忆）
- 同一个 `session_id` 连问 10 轮，看能不能解析“那病假呢”这类指代
- 第 10 轮问“总结一下上面说的”，测是否还记得第 1 轮
- 记录每轮 token、每轮是否触发裁剪（trace 里的 `[context]` 事件）
- **这是唯一能证明“记忆真的生效、裁剪真的有效”的东西** ——
  50 条评估题每题都是独立 session，根本测不到这两项能力

**工具扩展：4 → 6，并记录指标变化**

新增两个工具：

| 工具 | 参数 | 补什么盲区 |
|---|---|---|
| `list_documents` | 无 | “你们有哪些制度？”——现在模型只能盲目检索，答不出“一共 4 章” |
| `current_time` | 无 | “今年还剩几天年假”——模型不知道今年是哪年 |

**必须重跑主集评估并记录对比**：

| 工具数 | 动作准确率 | 平均 token |
|---|---|---|
| 4（基线） | **98.0%** | 6716 |
| 6（待测） | ? | ? |

**判断标准**：

- 掉 ≤ 2 点 → 可接受，保留
- 掉 > 2 点 → 逐个移除（先去掉一个再跑），定位是哪个工具造成了稀释

**这就是 tool selection dilution 的实测数据。** 对外解释时“工具多了会稀释选择”谁都会说，
能报出“4→6 个以后动作准确率从 98% 变成 X%”的人很少。

### 第 4 轮 · SSE 流式（约束 C8）

- `infra/llm.py` 加 `chat_stream()`（`stream=True`）
- `harness/loop.py` 加 `on_event` 回调 + `run_stream()`（**不动现有 `run()`**，保住 169 个测试）
- 四类事件：`token` / `citation` / `tool_call` / `done`
- 契约：`text/event-stream`，前端按类型分发

### 第 5 轮 · 前端（约束 C9/C10）

- `app/static/index.html` + `StaticFiles` 挂载，`GET /` 返回它
- 四个区块：上传面板 / 问答区（消费 SSE）/ trace 面板（可折叠）/ 评估页（指标打表）
- Gradio 只允许放 `tools/dev_ui/`，**不进主分支、不对外展示**

---

## 技术债

| # | 内容 | 影响 | 何时处理 |
|---|---|---|---|
| 1 | `context.py:247` 与 `loop.py:384` 各硬编码了一个工具名 | 换业务要改内核 | 等第二个同类工具出现再抽（已定：现在不动） |
| 2 | pytest 收集从 1.6s 涨到 10.6s | 开发体验 | 低优先级。单测本身仍 0.06–0.13s |
| 3 | 语料只有 6 页 / 14 chunk | 指标方差大 | 第 3 周换真实文档 |
| 4 | 评估只跑了一轮 | 无法估计稳定性 | 可选：3 次取多数 |
| 5 | R02（股权激励）仍编造“期权” | 幻觉 2 条之一 | 第 4 周优化项 |
| 6 | 变体集只有 6 类 | 语音转写 / 繁体 / 大小写未覆盖 | 暂不做 |
| 7 | 跨会话记忆未实现（只有 `session_id`，无 `user_id`） | 换个会话就失忆；“长期记忆”只能答没做 | 见下节“长期记忆” |

## 验证缺口（实现了但没证过）

> 这一类比技术债更危险：**代码写了，但从来没有在真实运行里生效过。**
> 被问到“效果如何”时，目前答不上来。

### 证据：trace 里各标记的实际出现次数

| 标记 | 次数 | 结论 |
|---|---|---|
| `[context]`（上下文裁剪） | **0** | 四级裁剪从未触发 |
| `loop_detected` / `max_steps` / `budget_exhausted` | **0 / 0 / 0** | 三重熔断从未触发 |
| **`truncated`（工具返回截断）** | **0** | 截断链路从未触发 |
| `llm_error` | **2** | 失败降级路径 **验证过** ✓ |
| `create_ticket` | 67 | 建单验证过 ✓ |
| `check_ticket_status` | 2 | 查单验证过（样本少） |
| `read_document_page` | 76 | 精读验证过 ✓ |

> **11/8 补验**：长对话测试用 6000 预算跑 12 轮，
> `[context]` 和「截断」两项 **每轮都触发**（详见 `LONG_CONVERSATION.md`）。
> **三重熔断仍未验** —— 长对话测试没造出重复调用场景。

**一个意外发现**：设计过一条链路——工具返回超 2000 字符 → 截断 + 打 `[truncated]` →
模型看到标记改用 `read_document_page` 精读。

但 `truncated` 出现 **0 次**，而 `read_document_page` 被调了 76 次。
**说明模型是自发去精读的，不是被标记提示的。这条设计只验证了后半段，
“标记能否引导模型”这个假设一次都没验过。**

### 按风险排序

评分 = 演示会碰到 × 容易被问 × 后果严重度（各 1–3 分）

| 排名 | 模块 | 演示 | 被问 | 后果 | 总分 | 状态 |
|---|---|---|---|---|---|---|
| **1** | **多轮会话记忆** | 3 | 3 | 3 | **9** | ✅ 已验（11/8） |
| **2** | **真实 PDF 摄入** | 3 | 2 | 3 | **8** | ✅ 已验 3 种排版 |
| **3** | **上下文裁剪** | 2 | 3 | 3 | **8** | ✅ 已验（6000 预算） |
| 4 | 工具返回截断 + `[truncated]` | 2 | 2 | 2 | 6 | ✅ 已验（12 轮全触发） |
| 5 | 三重熔断 | 1 | 3 | 2 | 6 | ✅ 已验（11/8） |
| 6 | `qdrant.delete_document()` | 2 | 1 | 2 | 5 | ✅ 上传已用到 |
| 7 | 并发（`memory.append` 读-改-写） | 1 | 2 | 2 | 5 | 承认边界 |
| 8 | `ticket.update_status()` | 2 | 1 | 1 | 4 | 可选 |

### 三项优先补的理由

| # | 为什么优先补 |
|---|---|
| **1 多轮记忆** | 多轮对话里用户一定会追问。“年假几天” → “那病假呢” 是最自然的对话方式。记忆不生效，整套“Agent 感”立刻塌掉 |
| **2 真实 PDF** | 上传是用户接触系统的第一个动作。现在只在手工生成的 6 页 PDF 上跑过。三个 ingest bug 都是在这份 PDF 上发现的，换个文档很可能再暴露三个 |
| **3 上下文裁剪** | 多轮场景绕不开“怎么控 token”。“做了四级裁剪”但从没触发过，等于这个模块是摆设 |

### 长对话测试：已完成（11/8）

`scripts/test_long_conversation.py` 跑完了，结果见本文件“第 2 项验收结果”。

### 熔断验证：已完成（11/8）

`scripts/test_breaker.py` 跑完了，结果见本文件“第 3 项验收结果”。
**顺带修了一个 `used_tokens` 混淆的 bug。**

### 验证缺口：已清零

截至 11/8，风险排序表里 8 项中：

- ✅ 6 项已验
- ⬜ 2 项是“承认边界”（并发）或“可选”（`ticket.update_status`）

**所有“必须补”的项目已全部完成。**

### 第 6–8 项：不用单独补

| 项 | 为什么 |
|---|---|
| `qdrant.delete_document()` | 写 `documents.py` 时必然用到（重复上传先删旧数据） |
| 并发 | **2026-12-11 已修**：`append` 从“读-改-写”改为事务内锁读（SQLite `BEGIN IMMEDIATE` / MySQL `SELECT ... FOR UPDATE`）。实测 20 线程同 session：改前只剩 1 条，改后 20 条全在 |
| `ticket.update_status()` | 补一个 `PATCH /tickets/{id}` 就验证了，5 分钟的事。演示时没人改状态 |

### 长期记忆：新功能，不是修 bug

只有 `session_id`，没有 `user_id`。SPEC 提过跨会话记忆的 key 设计（C3），未实现。

#### 业界参考：Anthropic 的 Agent Memory 四层（2026-11-06）

来源：`The components of agent memory`，Anthropic Engineering，2026-11-06（Lance Martin）
<https://www.anthropic.com/research/components-of-agent-memory>

它把“记忆”的边界划得很窄：**只算跨会话保留的知识**；改权重、单次会话内的
上下文学习、把旧轮次压成摘要（compaction）**都不算**。

| 层 | 存什么 | 特点 |
|---|---|---|
| Transcripts 原始记录 | 完整对话、工具调用、执行结果 | **唯一的事实源**，其余层都是它的缓存 |
| Memory Notes 笔记 | Claude 自己写的经验、错误原因、规则 | 会话中随手写，**写的时候就可能写错** |
| Memory Representations 表征 | Wiki、索引、交叉链接 | 从日志和笔记算出来的结构化知识 |
| Injected Context 注入上下文 | 少量高价值索引 | 每次会话开头加载，**必须很短**（Claude Code：`MEMORY.md` 前 200 行 / 25KB） |

**Dreaming（做梦）**：会话之间的离线流程 —— 回头翻 transcripts，按“上层对下层对账”
的原则改错笔记、合并重复、搭 wiki、把最要紧的提到注入层。
一句话原则：**原始日志是事实，其余都是缓存，缓存要定期对账。**

反直觉的实测结论：写 **413 份**笔记的模型在宝可梦任务上只拿 1 枚徽章，
写 **9 份**的拿 4 枚 —— 记忆的关键不是存多少，是筛得准不准、能不能纠错。

**这条数据的可信度**：Anthropic 自测，宝可梦每模型只跑一次，wiki 实验仅 24–25 题，
无第三方复现。另外网传“87% vs 73% 是 dreaming 带来的提升”是错的，那组数字
是部分并购题上“wiki 检索 vs 纯搜索”的对比。

#### 本项目现状：四层一层都没有

| Anthropic 的层 | 本项目 | 说明 |
|---|---|---|
| Transcripts | ⚠️ 部分 | `data/traces/*.jsonl` 有完整记录，但设计用途是调试回放，不是记忆的取证源 |
| Memory Notes | ❌ | 无 |
| Representations | ❌ | 无，且原文自测显示单文档场景无明显收益 |
| Injected Context | ❌ | 无，新会话不带任何历史 |

**所以：任何对外表述里都不能写“参考 Anthropic 记忆架构实现了 X”。**
本节的用途是记录业界参照系与差距，不代表实现。

#### 如果要做的顺序（按收益排序）

1. 先让 transcripts 可检索（把已有 trace 变成搜索入口），成本最低
2. 再加 `memory_notes`：会话结束时一次 LLM 调用抽 0–3 条，带 `source_trace_id` 可回溯
3. 注入：新会话按重要性取 top 3–5 拼进 system prompt
4. 最后才考虑结构化表征（wiki）—— 原文数据不支持单文档场景做这一层

**优先级低于“把已有的东西证过”** —— 先证明现有能力真的能用。

---

## 第 4 轮：SSE 流式（已完成 11/8）

### 一个架构决定：`run()` 必须是 `run_stream()` 的收集器

最初打算“不动 `run`，新加 `run_stream`”。问题是：
API 上线跑 `run_stream`，如果测试只覆盖 `run`，
那 174 个测试守的就是一段**永远不会执行的代码**。

改成：`run_stream` 是唯一实现，`run()` 消费它取 `done` 事件。

**逻辑一行不重复，测试覆盖的就是上线路径。**

### 实测事件流（单问题）

```
tool_call  × 2
citation   × 2
token      × 194     ← 真流式，不是跑完再切片
done       × 1
```

### 中途断开：修了一个真 bug

原本收口（`tracer.finish` / 写记忆）在循环**之后**。客户端断开时会跳过，
导致 trace 残缺、对话不进历史。

修复过程中发现两件只有真测才能发现的事：

| # | 发现 | 后果 |
|---|---|---|
| 1 | **实际断连抛的是 `asyncio.CancelledError`，不是 `GeneratorExit`** | 只捕 `GeneratorExit` 会漏——trace 里的 `stop_reason` 会是初始值 `max_steps`（误归因） |
| 2 | **task 被 cancel 后，`finally` 里的 `await` 会立即再抛 `CancelledError`** | `_remember` 里的 `await to_thread` 根本跑不完，记忆依旧丢 |

**修法**：

- `except (GeneratorExit, asyncio.CancelledError)`，**两者都重新抛**
- `await asyncio.shield(self._remember(...))` —— 让内部协程在后台继续
- 新增 `StopReason.CANCELLED`，不把断连归到 `max_steps`
- `partial_text` 在循环外累积，保留已生成的部分

**实测结果：**

```
断开前 trace 行数   948
断开后 trace 行数   949
stop_reason         cancelled        ✅
会话记忆            2 条              ✅
  user:      试用期员工能休年假吗？
  assistant: 我先                        ← 模型刚生成的 2 个字
```

**最后那个“我先”很关键**：说明“保留已生成部分”是真的做了，
而不是只写一句降级文案。

> **这一条在值得展开**：多数人只知道“客户端断开要 finally 收口”，
> 不知道断连抛的是 `CancelledError` 而不是 `GeneratorExit`，
> 更不知道 cancel 之后 `finally` 里的 `await` 会立即失败。

---

## 第 5 轮：前端（已完成 11/9）

`app/static/index.html`，703 行单文件，零构建。`GET /` 返回它。

### 实测结果（Playwright + 系统 Edge）

| 检查项 | 结果 |
|---|---|
| 页面加载 | ✅ |
| **流式逐字增长** | ✅ 采样到 6–8 个不同长度值（21 → 71 → 138 → … → 368） |
| tool_call 累积渲染 | ✅ 4 条 |
| 多轮会话 | ✅ session_id 保存，第二轮带上上下文 |
| 停止按钮（前端断连） | ✅ 页面不崩、显示中断提示 |
| JS 错误 | ✅ 无 |
| **citation 渲染** | ❌ **未验到**（见下） |

### citation 未验的原因：环境，不是代码

Qdrant 在这台机器上**反复崩溃**：

```
Docker Desktop 启动 → 吃 3.8 GB（可用内存 5379 → 1576 MB）
→ Qdrant 容器起来 → 几十秒后 daemon 退出（WSL 发行版 Stopped）
```

服务端因此一直报 `degraded`，检索全部失败，**没有引用可渲染**。

**但降级路径反而被验证了**：Qdrant 不可用时，Agent 会
（1）尝试 3 次检索、（2）如实说“检索服务故障，不是手册没有”、
（3）自动建 P1 故障工单。**这比正常路径更能说明系统是抗造的。**

### 会话可恢复：刷新不丢对话（已完成 11/11）

**问题**：`session_id` 只活在 JS 内存里，刷新页面就变 `null`，下次提问直接开新会话。
服务端的 SQLite 历史还在，但前端拿不回来。

#### 接口：`GET /qa/session/{session_id}`

```json
{"session_id": "s-0e9d52c20531", "messages": [
  {"role": "user", "content": "年假有几天？"},
  {"role": "assistant", "content": "年假天数按累计工作年限确定…"}
]}
```

两个设计决定：

| 决定 | 理由 |
|---|---|
| **历史不塞进 SSE 的 `done` 事件** | `done` 只该携带“这一轮”。历史每轮都在变长，混进去会让每一帧都变大，前端还得去重 |
| **不存在返 404，不返空列表** | 404 是“这个 id 废了，清掉你本地存的”的明确信号；返空列表会让前端一直复用死 id，看上去像“模型突然忘事” |

出参只暴露 `role` / `content`，存储里多出的键会被裁掉（和 `CitationOut` 同一套思路）。

#### 前端：本地只存 id，后端是唯一真相

```javascript
const SESSION_KEY = "kb_session_id";
sessionId: localStorage.getItem(SESSION_KEY) || null,
```

`restoreSession()` 把四种情况分开处理：

| 状态 | 处理 |
|---|---|
| 无 id | 什么都不做 |
| **401** | 口令问题，**不销毁会话**（否则填错口令就把历史丢了） |
| **404** | 会话真没了，清本地 id 静默开新会话 |
| 200 但无消息 | 会话存在但还没问答，保留占位 |

额外加了「新建会话」按钮：否则刷新后永远接上一轮，用户无法主动开新对话。

#### 实测（公网 47.93.237.92，Playwright + Edge）

| 步骤 | 结果 |
|---|---|
| 第一轮「年假有几天？」 | ✅ 答出 5/10/15 天，`session_id=s-0e9d52c20531` |
| 第二轮「那病假呢？」 | ✅ 答出病假材料 + 80% 工资（承接上文） |
| **刷新页面** | ✅ **user=2 agent=2，与刷新前的 4 条完全一致** |
| **第三轮「我刚才问了你什么？」** | ✅ 「你刚才问了两件事：1. 年假有几天… 2. 病假呢…」——**模型确实读到了历史** |
| 新建会话按钮 | ✅ `session_id=None`，消息清空 |
| JS 报错 | ✅ 无 |

测试：`tests/test_api.py` 新增 3 条（正常序列 / 404 / 剔多余字段），全量 **190 个通过**。

#### 顺手：`./app/static` 挂进容器

```yaml
volumes:
  - ./data:/app/data
  - ./app/static:/app/app/static:ro   # 改前端不用重建镜像
```

之前改一行 CSS 都要 `docker compose up -d --build`（因为 `static/` 是 COPY 进镜像的）。
现在改完刷新浏览器就生效。只读挂载 —— 容器不需要写它。

### 三个实现细节

1. **答案区流式用 `insertAdjacentText`**，不重建 DOM
   （每个 token 都 `innerHTML = ...` 会重排整棵树）
2. **`done` 后做一次极简 Markdown 渲染**（加粗/列表/换行）
   流式期间纯文本，因为半截的 `**` 渲染出来是脏的
3. **SSE 解析要留不完整的尾巴**

```javascript
const parts = buf.split("\n\n");
buf = parts.pop();          // 最后一段可能不完整
```

**不这么做**：事件被网络切成两块时 `JSON.parse` 抛异常，表现为“偶尔丢字”。

### 顺手修的两个真 bug

| bug | 后果 | 修法 |
|---|---|---|
| `lifespan` 里 `ensure_collection()` 硬失败 | Qdrant 不在 → **整个服务起不来** → 前端连页面都打不开 | 降级启动，`/health` 报 degraded |
| 健康检查缓存“启动时失败” | Docker 晚起 3 秒，`/health` 就**永远** degraded | 每次真实探，加 3 秒超时 |

### 演示前必须做的一件事

**先确认 Docker 稳定再起服务**：

```powershell
docker ps                                    # daemon 活着
docker start kb-qdrant
# 连续 3 次成功才算稳定
1..3 | % { Invoke-RestMethod http://127.0.0.1:6333/healthz; Start-Sleep 2 }
```

**内存不够时**：先停 Python 服务（BGE 占几百 MB）再起 Docker，
反过来内存会不够。

### 真实 HTTP 断连补验（11/10）

单元测试用 `gen.aclose()` 验过中断标记，但那是 `GeneratorExit`。
真实浏览器断连走 `CancelledError`。两者共用同一个 except 分支，
但**推理不等于证据**，所以用 Playwright 跑了一遍真实断连。

**四项全过：**

| 检查项 | 结果 |
|---|---|
| trace 的 stop_reason | ✅ `cancelled` |
| 记忆带中断标记 | ✅ |
| 第二轮答对题（问住宿 → 答住宿） | ✅ |
| **第二轮没接着半截内容写** | ✅ 开头无“继续/接着/刚才” |

**记忆里的实际内容**：

```
user:      试用期员工能休年假吗？
assistant: I'll search the knowledge base for relevant policies.

[本轮回答因连接中断而未完成，以上内容不完整]
```

**一个新发现**：断在**工具调用阶段**时，`partial_text` 累积的是
模型的“旁白”（“I'll search…”），不是最终答案。

这比断在正文中间更有信息量——下一轮模型能看出
“上一轮刚开始检索就断了”。

**测试脚本的一个坑**：停止后前端拿不到 `session_id`——
它只在 `done` 事件里返回，而结果是“答到一半就停”，`done` 永远不会到。
所以脚本改成从 SQLite 直接查最新 session（记忆不依赖 Qdrant，降级时也能验）。

---

## 第 6 轮：语料扩充 v2（11/12）

把语料从 **1 份 / 6 页 / 14 chunk** 扩到 **4 份 / 25 页 / 54 chunk**。

### 新增的 3 份文档

| 文档 | 页 | chunk | 埋的钩子 |
|---|---|---|---|
| 考勤与休假管理办法 | 5 | 13 | 年假“统一 5 天”（vs 手册按工龄）<br>迟到“15 分钟内不扣款”（vs 手册 30 分钟）<br>病假工资“详见《员工手册》3.2”→ **引用链** |
| 费用报销管理办法 | 6 | 14 | 住宿标准“详见《员工手册》5.2”→ **引用链**<br>报销时限“45 日”（vs 手册 30 日）<br>“超标准部分自理”条件判断 |
| IT 设备与账号管理规范 | 6 | 13 | 多步申领流程<br>“涉密数据参照公司保密管理制度”——**该制度不存在** |

生成脚本：`scripts/corpus_content.py`（内容）+ `scripts/make_corpus.py`（**自动分页**）。

**为什么重写一个生成器**：旧脚本是手写“每页一个 tuple”，内容一多就会撞上
`insert_textbox` 放不下时**静默丢弃内容**的问题。新引擎放不下就换页，还放不下就按句号劈开。

分块结果：章节标题全部识别正确，**页眉页脚零泄漏**，无内容丢失。

---

### 指标对比（同一套 50 条题）

| 指标 | v1（14 chunk） | v2（54 chunk） | 变化 |
|---|---|---|---|
| Recall@5 | 100.0% | 100.0% | — |
| **MRR** | **0.963** | **0.817** | **↓ 0.146** |
| 引用准确率 | 100.0% | 100.0% | — |
| 应拒答率 | 100.0% | 100.0% | — |
| 误拒率 | 0.0% | 0.0% | — |
| 关键点覆盖 | 86.5% | 84.7% | ↓ 1.8 |
| 幻觉条数 | 4 | **2** | ↓ 2 |
| 动作准确率 | 98.0% | 96.0% | ↓ 2 |
| 平均 token | 7674 | 8102 | +428 |

**MRR 掉 0.146、Recall 不掉** —— 这是本次最有信息量的一条：
正确答案仍然在 top5 里（检索没垮），但**从第 1 名滑到了第 2-3 名**。
这就是“语料从 1 份变 4 份”该有的代价，以前那个 0.963 是“库里只有一份文档”撑出来的。

#### 按题型看，差距很明显

| 类型 | 条数 | 关键点覆盖 | 动作准确 |
|---|---|---|---|
| 直接事实 | 29 | 90.5% | 100.0% |
| **跨段落多跳** | **16** | **70.3%** | 93.8% |
| 应拒答 | 5 | — | 100.0% |

多跳题的关键点覆盖率比直接事实低 **20 个点**——以前 14 个 chunk 时“多跳”只是在
同一份文档里跨段落，现在是真的跨文档了。

---

### 两个只有扩语料才会暴露的问题

#### 1. 拒答判定被领域词汇撞了（已修）

第一轮跑完，报告里冒出 **27 条“误拒答”**，但汇总里误拒率是 0.0%。两个数字矛盾。

查下来是两个原因：

| 原因 | 命中数 | 实际情况 |
|---|---|---|
| `未规定` | 16 | 答案里写“该条款**未规定**申请材料”——这是**补充说明**，不是拒答 |
| `知识库中` | 10 | “根据**知识库中**的《员工手册》”——这是**正常引用** |

根因：旧判定是“词出现就算拒答”，而语料变多后答案变长、补充说明变多。
实测 6 条误判里，**4 条的 marker 出现在第 280 字之后**。

**修法两处**：

1. `detect_refusal` 只看答案前 120 字（结论区）
2. 词表改成正则：`(知识库|手册|文档|制度|资料).{0,20}(没有|未|查不到|暂无|无法).{0,20}(规定|条款|信息|内容|条文|相关)`
   —— 拒答措辞太活（“知识库**里**没有…规定”、“知识库中**暂无**…信息”），词表写不尽；
   但“根据知识库中的…”是引用，所以**否定词不能省**。

结果：误判 27 → 16 条，**应拒答率从 0.8 恢复到 1.0**（旧版其实漏判了 R01）。

剩下的 11 条是**词表法的能力上限**，不是 bug：

- “**如果**手册没有单独规定，那么…”—— 条件句，语义上是回答不是拒答
- “有。陪产假 15 天。补充：该条款未说明申请材料”—— 局部声明缺失

报告标签也改成了和汇总同口径（`refused and not citation_ok`），否则会冒出一堆假阳性。

#### 2. 两条 must_not 失效（已修）

| 题 | 原断言 | 为什么失效 | 改法 |
|---|---|---|---|
| D09 | `must_not: ["不能报销"]` | 新语料写了跨年度报销截止日，今天已过期——**“不能报销”是正确答案** | 清空 must_not |
| D13 | `must_not: ["10000 元"]` | 报销办法 4.1 真的写了 10000 元（手册是 5000）——**两份文档冲突** | 清空 must_not，key_points 改成要求**同时识别 5000 和 10000** |

**D13 是真冲突**（不是语料写错）：

```
员工手册 5.3          单笔超过 5000 元需总经理审批
费用报销管理办法 4.1   10000 元以上的由总经理审批
```

改成“要求识别两个数字”，比原来那道单点题更有价值——它考的是“发现制度打架”。

---

### 批次拆分：100 条的总指标不能直接和 50 条比（11/12 补）

样本从 50 扩到 100 后，总指标看起来“变好”了：关键点 84.7% → 89.4%，MRR 0.817 → 0.892。
**这个变好是假的。** 给每题加上 `batch` 字段拆开看：

| batch | 条数 | 关键点 | 动作准确 | 幻觉 | 平均 token | 平均步数 |
|---|---|---|---|---|---|---|
| **v1**（旧 50 条） | 50 | **84.3%** | 94.0% | **2** | 7532 | 2.56 |
| **v2**（新 50 条） | 50 | **88.8%** | 96.0% | **0** | 7724 | 2.68 |

两批总体只差 4.5 个点。但拆到题型，差距就出来了：

| 分组 | 条数 | Recall | 关键点 | 动作 | token |
|---|---|---|---|---|---|
| v1/direct | 29 | 100% | 92.5% | 100% | 5402 |
| **v1/multi_hop** | **16** | 100% | **69.3%** | 93.8% | 9045 |
| v1/refusal | 5 | — | — | **60.0%** | 15041 |
| v2/direct | 6 | 100% | 95.8% | 100% | 4217 |
| **v2/multi_hop** | **24** | 100% | **92.0%** | 100% | 5722 |
| v2/conflict | 10 | 100% | 76.7% | 100% | 9499 |
| v2/refusal | 10 | — | — | 80.0% | 12861 |

#### 结论一：老题在新语料下几乎没变

v1 的关键点 84.3%（50 条那版是 84.7%）、动作 94.0%（那版 96.0%）、幻觉 2 条（那版 2 条）。
**召回率仍然 100%** —— 语料从 14 chunk 扩到 54 chunk，老题该找的 chunk 仍然在 top5 里。

唯一的变化是 MRR（0.963 → 0.817），即“从第 1 名滑到第 2-3 名”。

#### 结论二：新多跳题比老多跳题容易 22.7 个点

69.3% → 92.0%，同时平均 token 从 9045 降到 5722（少 37%）。

**原因不是模型变强了，是我写题的方式变了：**

| | v1 多跳题 | v2 多跳题 |
|---|---|---|
| key_points 风格 | 抽象（“具体金额需自行计算”“未规定加班抵扣”） | **直接抄原文**（“500 元”“3 个月内”“分管副总”） |
| 题目结构 | 含“制度没写”的推理题 | 基本是“两份文档各取一条规则拼起来” |

这是典型的**自证偏差**：出题人知道答案在哪，会不自觉地让断言贴着原文措辞。

#### 结论三：一个反直觉的发现——老拒答题更不愿意转单

| | 条数 | 动作准确 |
|---|---|---|
| v1/refusal | 5 | **60.0%**（R01 / R05 两条没转单） |
| v2/refusal | 10 | **80.0%** |

v1 的拒答题平均 token **15041**，是全部组里最高的 —— 模型在“答不出来”时会反复检索、展开长解释，
最后选择“如实说没有”而不是“转工单”。

**两种都是合理产品行为。** 真正值得记的是：**同一道题（R01/R05）在不同运行里会时而转单时而直接答**，
这个决策不稳定。

#### 所以：以后报指标必须带 batch

单看 89.4% 会让人以为系统变强了；实际上 **v2 的多跳题把平均值抬高了 4.5 个点**。
跑 A/B 对比时，要用 **同一批次** 做对比，不能拿“100 条的新版”比“50 条的旧版”。

### v2 多跳题加难尝试（11/12 晚，结果不如预期）

把 24 条 v2 多跳里的 15 条最直白的改成**场景题**（给具体日期/金额/人数，让模型自己判断适用哪条规则）。

#### 改动思路

| 原题 | 改后 | 新增的推理点 |
|---|---|---|
| 病假要交什么材料 | 只交了社区医院的诊断书，HR 说不合规，合理吗 | 社区医院 ≠ 二级以上 |
| 出差餐费住宿怎么报 | 去广州出差 3 天能报多少 | 广州→一线；3×100=300 |
| 请 3 天年假找谁批 | 工龄 5 年想休 4 天，找谁批 | 4 天落在 3–5 区间 |
| 招待费人均标准 | 2 重要客户 + 1 一般客户，预算按多少 | **“就高标准执行”那句** |
| 忘记打卡能补几次 | 本月已补 3 次，还能补吗 | 额度已用满 |
| 加班要提前申请吗 | 故障加班到 11 点没申请，算加班吗 | 紧急故障属于例外 |

**断言设计**（用户明确要求避开“必须出现某个词”）：
- `key_points` 只放**中间结论**（“就高标准”“超额”“分管副总”），不放原文数字
- `must_not` **全部清空**（15 条里 13 条是空），改由 key_points 正向验证

#### 结果：token 涨了，准确率反而涨了

| 指标 | 加难前 | 加难后 | 变化 |
|---|---|---|---|
| kp 总数 | 79 | 75 | -4 |
| kp 命中数 | 73 | 71 | -2 |
| 每条平均 kp 数 | 3.29 | 3.12 | -0.17 |
| **平均 token** | **5722** | **6269** | **+547（+9.6%）** |
| **平均延迟** | **4059ms** | **4808ms** | **+749（+18.4%）** |
| **加权覆盖率** | **92.4%** | **94.7%** | **+2.3%** |
| Recall@5 | 100% | **95.8%** | ↓ 4.2（M29 未命中） |
| 动作准确 | 100% | 100% | — |

#### 诚实的结论：场景化只增加了“思考量”，没增加“错误率”

逐条看，**24 条里只有 2 条覆盖率下降**：

| 题 | 变化 | 为什么 |
|---|---|---|
| **M31** | 4/4 → **2/3** | 唯一真正生效的：模型**没答出“就高标准执行”和 1200** |
| M27 | 4/4 → 3/4 | 漏了一个考点 |
| 其余 22 条 | 持平或上升 | — |

**为什么没变难：**

1. **kp 数从 3.29 降到 3.12** —— 分母变小，覆盖率自然升。这是我自己挖的坑。
2. **断言仍然偏宽**：把 key_points 写成“分管副总”这种**名词**，模型只要提到就命中；
   真正的推理题应该要求**结论**（如“已超期”“不能补”“按 1200”）。
3. **场景描述主要增加的是 token，不是错误**：模型多看几行上下文就能答对。
   证据：M22 的 token 从 4749 涨到 9002（+90%），但依然 3/3。

#### 唯一成功的例子：M31

它和其余 14 条的区别是：**答案不在任何一句话里**。
必须把“2 重要客户 + 1 一般客户”和文档里“同一次招待涉及多类对象的按就高标准执行”
两条信息**接起来**，才能得出 1200。其他题只是“把场景关键词映射到对应条款”，一步就能到。

**结论：要真正加难，应该复制 M31 的模式（要求跨句组合推理），
而不是只给问题加一个场景壳。**

#### 一个额外的真实发现

**M29 检索未命中**（Recall 100% → 95.8%）。它是场景化的：

```
原：“旷工怎么处理？”          → 命中 2.2 节
现：“我上周连续 3 天没去上班也没请假，HR 说可以开除我” → 没命中
```

**用户真实就是这么问的。** 所以场景化确实降低了检索命中率——
这不是退步，是把“口语化查询对检索的影响”这个真实难点暴露出来了。

### 一个必须记下来的方差证据

同一配置（6 工具、54 chunk、同一批题）连着跑三次：

```
动作准确  98.0%  →  98.0%  →  96.0%
```

**同一套题、同一个模型、同一份语料，动作准确率能差 2 个点**（R05 在最后一次从
ticket 翻成了 answered）。

这条直接支持了之前那个结论：**50 条样本的单项指标方差 ±5~20 点，A/B 对比必须多次取平均**。

### 本次的局限（写进 `docs/BASELINE.md`）

- 语料是**合成数据**，仿真实制度结构编写；结论仅对本语料成立，不能外推到真实企业文档
- 真实语料的难点（扫描件、手写批注、多版本混排）**未覆盖**
- v2 只跑了**一轮**，上面的数字仍是单次快照

---

## 部署（已完成 11/10）

### 交付物

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 应用镜像：非 root、apt/pip/HF 全走国内源、模型预热、healthcheck |
| `.dockerignore` | 排除 `.venv` / `.env` / `data` / `docs` |
| `docker-compose.yml` | app + qdrant，named volume 持久化 |
| `app/main.py::_auto_ingest` | 首次启动自动入库（幂等） |

### 验收结果（清空 volume 后从头跑一遍）

| 检查项 | 结果 |
|---|---|
| 镜像构建 | ✅ `kb-agent-app:latest` 1.59GB |
| `kb-qdrant` | ✅ `Up (healthy)` |
| `kb-agent` | ✅ `Up (healthy)` |
| 自动入库 | ✅ `[AUTO_INGEST] 员工手册.pdf: 14 chunks` |
| `/health` | ✅ `{"status":"ok","chunks":14,...}` |
| 启动耗时 | ✅ 约 10 秒，日志里没有 `Fetching`（模型来自镜像内缓存） |

复现命令：

```bash
docker compose down -v      # 清空 Qdrant volume，让 AUTO_INGEST 真的跑一遍
docker compose up -d --build
docker compose logs app | grep AUTO_INGEST
curl http://localhost:8000/health
```

### 跑通之前踩的三个坑

三条都不是「配置写错」，而是**只有真的在容器里跑才会暴露**的问题：

#### 坑 1：apt 连不上 deb.debian.org，构建卡满 5 分钟后 exit 100

同一台机器、同一时刻在容器里实测三个源：

| 源 | 结果 |
|---|---|
| `deb.debian.org` | 200，但单请求 **16.6 秒**，Packages 索引直接超时 |
| `mirrors.tuna.tsinghua.edu.cn` | **403 Forbidden**（0.4 秒返回） |
| `mirrors.aliyun.com` | **200，0.11 秒** |

修法：构建前换阿里云源。注意 Debian 12+ 把源写在
`/etc/apt/sources.list.d/debian.sources`，老版本是 `/etc/apt/sources.list`，两处都要兜：

```dockerfile
RUN for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
        [ -f "$f" ] && sed -i 's|http://deb.debian.org|http://mirrors.aliyun.com|g' "$f"; \
    done; \
    apt-get update && apt-get install ...
```

#### 坑 2：hf-mirror 不支持 Xet，下载会「静默卡住」

新版 `huggingface_hub` 默认走 Xet 传输协议，`hf-mirror.com` 不支持。
失败方式极其坑人：**不报错、不超时、进度条停在 `3/5` 十分钟不动**。

修法：`HF_HUB_DISABLE_XET=1` 退回普通 HTTP。慢（实测 ~90KB/s，95MB 要 17 分钟），
但能跑完，而且只跑一次——烤进镜像层后重建不再下载。

#### 坑 3：模型烤进镜像了，运行期却当成空缓存重下 95MB（最隐蔽）

两个原因叠加，缺一不可：

**① `Embedder.from_settings` 硬编码了 Windows 缓存路径**

```python
# 改之前
cache_dir=Path(r"E:\DevCaches\fastembed"),
```

在 Linux 里这**不是一个路径**，而是一个带反斜杠的普通目录名，
相对 `/app` 解析成 `/app/E:\DevCaches\fastembed` —— 永远不存在。
fastembed 于是每次都判定「没有缓存」，重新下载 95MB，
`/health` 卡在启动期二十多分钟。

```python
# 改之后：容器读环境变量，本地开发仍走 E 盘
cache_dir=Path(os.getenv("FASTEMBED_CACHE_PATH") or r"E:\DevCaches\fastembed"),
```

**② fastembed 默认缓存目录的属主不对**

fastembed 默认缓存到 `tempfile.gettempdir()/fastembed_cache`。构建期是 root，
运行期是 appuser —— 缓存目录不可写，实测 `touch` 直接 Permission denied，
拿不到锁文件同样判定缓存无效。

修法（Dockerfile，接在模型预热之后）：

```dockerfile
RUN mv /tmp/fastembed_cache /models/fastembed_cache
ENV FASTEMBED_CACHE_PATH=/models/fastembed_cache
```

`mv` 是同层内重命名，不产生第二份；`/models` 本来就在
`chown -R appuser:appuser /app /models` 里，属主一并解决。

**为什么 `ENV` 放在预热之后**：Docker 的层缓存从第一处改动往后全部失效。
放进顶部那个 `ENV` 块，预热层立刻作废，又得重下 95MB。放在预热之后，
预热层能命中缓存（实测重建只花几十秒）。

### 本机开发怎么跑（不起容器）

```bash
# 只起 Qdrant（几百 MB，能撑住）
docker compose up -d qdrant

# 应用用本地 venv 跑（Linux/macOS）
AUTO_INGEST=true python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**Windows PowerShell**：

```powershell
docker compose up -d qdrant
$env:AUTO_INGEST="true"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**这是本地开发/调试的快捷方式**，用来快速改代码；验收一律以容器为准（容器里才有
非 root、挂载、服务名解析这些差异 —— 坑 3 就是只在容器里才暴露）。

### 关键配置点（以后改的时候不要踩回去）

| 点 | 不做会怎样 |
|---|---|
| `QDRANT_URL` 用服务名 `qdrant` | 容器里的 localhost 指自己，连不上 |
| `libgl1` / `libglib2.0-0` | PyMuPDF 报 `ImportError: libGL.so.1`，表现像“本地能跑容器不行” |
| 构建期预热模型 | 首个用户等 20-30 秒下载 |
| `HF_ENDPOINT` 镜像站 | 构建时 huggingface.co 拉不动 |
| `.env` 走 `env_file` | API key 会被烤进镜像层 |
| `.dockerignore` 排除 `.venv` | 构建上下文多几百 MB，慢十倍 |
| apt 换阿里云源 | deb.debian.org 单请求 16.6s，Packages 超时，构建 exit 100 |
| `HF_HUB_DISABLE_XET=1` | hf-mirror 不支持 Xet，进度条停在 3/5，不报错也不前进 |
| `FASTEMBED_CACHE_PATH` + 缓存搬 `/models` | 每次启动重下 95MB，`/health` 卡启动期二十多分钟 |
| `ACCESS_TOKEN` 部署前必须设 | 不设就是裸奔，`/qa/ask` 背后的 LLM key 会被扫描器刷 |

---

### 访问控制：口令 + 限流（已完成 11/11）

公网暴露前必须先有这一层：`/qa/ask` 背后是 DeepSeek 的按量计费接口，
没有口令等于把 key 交给扫描器。

**实现**：`app/api/auth.py`，纯 ASGI 中间件。

| 设计点 | 为什么 |
|---|---|
| **纯 ASGI，不用 `BaseHTTPMiddleware`** | 后者会包住 `send`，把响应体缓冲在自己的层里 —— SSE 会从“逐 token”退化成“攒完再发” |
| **白名单 `/`、`/health`、`/static/*`** | 首页不放行就没地方输口令；`/health` 要给探活和状态灯用 |
| **`/docs`、`/openapi.json` 不白名单** | 公网暴露接口清单等于给扫描器送地图 |
| **先限流、后鉴权** | 反过来的话，猜口令不消耗配额，等于免费重试 |
| **`hmac.compare_digest`** | `==` 在第一个不同字节就返回，能被时序攻击逐字节猜出口令 |
| **滑动窗口（deque 存时间戳）** | 固定窗口有边界问题：第 59 秒打满、第 61 秒又能打满 |

**配置**（`.env`，见 `.env.example`）：

```bash
ACCESS_TOKEN=              # 空 = 不鉴权（本地开发/测试）
RATE_LIMIT_PER_MINUTE=60
```

**实测（11/11，`ACCESS_TOKEN=test-secret-123`）**：

| 请求 | 结果 |
|---|---|
| `GET /health` 无 header | 200 ✓ 白名单 |
| `GET /` 无 header | 200 ✓ 白名单 |
| `GET /documents` 无 header | **401** ✓ |
| `GET /documents` 错口令 | **401** ✓ |
| `GET /documents` 对的口令 | 200 ✓ |
| `GET /docs` 无 header | **401** ✓ |
| `POST /qa/ask/stream` 无 header | **401** ✓ |
| `POST /qa/ask/stream` 带 header | 200，**token × 176 / tool_call × 1 / citation × 1 / done × 1** ✓ 流式未被缓冲 |
| 连打 `/health` | 第 **53** 次首次 429（此前已消耗 8 次，额度 60，完全吻合） ✓ |
| 前端（Playwright） | 无 JS 报错；口令存 localStorage；文档列表加载出「员工手册.pdf · 6 页 · 14 chunks」 ✓ |

**测试**：`tests/test_auth.py` 10 条，全量 **187 个通过**。

**已知边界**：限流状态在进程内存，多 worker 时额度 = 配置 × worker 数，重启清零。
要跨进程得放 Redis —— 对演示站是过度设计。

---

### 公网部署实录（11/11，阿里云轻量 2 核 2G）

首次把服务真的跑到了一台公网服务器上。

**实测环境**：Ubuntu 24.04.2 / 2 核 / 标称 2G（实际可用 **1613 MB**）/ 40G 盘。

| 步骤 | 结果 |
|---|---|
| 加 2G swap | ✅（`free` 里 Swap 2047 MB） |
| 装 Docker（Ubuntu 源 `docker.io`，非 `get.docker.com`） | ✅ 29.1.3 + compose 2.40.3 + buildx 0.30.1 |
| 配 registry-mirrors | ✅ daocloud 生效 |
| 代码上传（GitHub 不通，改走 tar + SFTP） | ✅ 780KB / 118 文件 |
| **镜像构建** | ✅ **约 4 分钟**（服务器带宽比家里快很多） |
| 容器启动 + 自动入库 | ✅ `[AUTO_INGEST] 员工手册.pdf: 14 chunks` |
| `/health` | ✅ `{"status":"ok","chunks":14}` |
| 鉴权 | ✅ 无 header 401 / 带 header 200 |
| **流式** | ✅ **221 个 token 帧**，`stop_reason=answered`，3.37s |

**内存实测（推翻了之前的保守估算）**：

```
kb-agent   254 MiB
kb-qdrant  108 MiB
可用      847 MB（swap 使用 0）
```

稳态只占 **约 360 MB**。2 核 2G 完全够用，swap 只在构建时被用上。

#### 新踩的坑：Linux 上的 `data/` 目录权限

容器里以 `appuser`（uid 10001）运行，而解压出来的 `data/` 归 root：

```
sqlite3.OperationalError: unable to open database file
ERROR:    Application startup failed. Exiting.
```

表现是容器 **反复重启**（`restart: unless-stopped`），`docker ps` 显示 `Restarting`。

**修法**：`chown -R 10001:10001 /root/kb-agent/data` 后重建容器。

**为什么本机永远碰不到**：Docker Desktop 的 bind mount 会把权限放开，
容器里怎么写都行；Linux 上 bind mount 保留宿主机的 uid/gid，权限是真生效的。
**这类问题只有真机部署才会暴露。**

#### 口令策略：公开 + 限流（11/11 调整）

第一版口令是 24 位随机串，README 里写的是「见 README」。
**问题是访问者点开链接会打不开**，大概率直接关掉。

改成公开口令 `kb-demo-2027`，同时把限流从 60 降到 **20 次/分钟/IP**：

| 理由 | 说明 |
|---|---|
| 演示价值 > 保密 | 一个访问者最多点几次，能打开比猜口令重要 |
| 扫描器不会打它 | `/qa/ask` 需要知道接口路径和 JSON 结构，不是通用扫描目标 |
| 成本有上限 | 20 次/分钟 × 60 分钟 × 约 5000 tokens，封顶后自然停 |

**这是一个明确的取舍，不是疏忽。** 真要做成产品，得换用户体系 + Redis 限流
+ 按用户配额，而不是一个共享口令。
#### 另一个只有真机才暴露的：GitHub 不通

服务器 `curl https://github.com` 返回 `000`，`git clone` 直接不可行。
改用本地 `git archive` 打包 + SFTP 上传（包内包含 `data/corpus/员工手册.pdf`，
否则 `AUTO_INGEST` 找不到 PDF）。

---

## 第 7 轮：存储层可切换后端（11/13）

把持久化从「写死 SQLite」改成「两套实现，一个配置切换」。

### 交付物

| 文件 | 作用 |
|---|---|
| `app/infra/db.py` | Dialect（方言）+ 连接池 + 后端抽象 |
| `app/infra/db_stores.py` | `MySQLSessionMemory` / `MySQLTicketStore` |
| `scripts/verify_mysql.py` | 三阶段验证：write / read / degraded |
| `tests/test_db_backend.py` | 14 条单测（13 跑 + 1 条真库默认 skip） |
| `docker-compose.yml` | 新增 `mysql:8.4` 服务 + named volume |

**SQLite 版一行未改**：`harness/memory.py` 和 `app/services/ticket.py` 保持原样，190 个测试的构造路径不变。

### 为什么并存，不直接替换 SQLite

| 方案 | 问题 |
|---|---|
| 直接换 | ①190 个测试全部要连 MySQL，CI 变慢且脆弱 ②本地开发要先起容器 ③**运维“为什么换”这个问题还是答不出来** |
| 并存 + 可切换 | ①测试仍跑 SQLite，秒级 ②本地零依赖 ③**切换依据本身就是最有价值的说明** |

**一句话**：直接换是把问题藏起来，并存是把判断讲出来。

### 四类关键决定

| 决定 | 理由 | 不这样做会怎样 |
|---|---|---|
| **不抽 Repository 接口，只两套类** | 方法签名一致就够；抽接口要两套实现各写一次空方法 | 多一层抽象但零收益 |
| **MySQL 用同步驱动 pymysql** | 调用方已经在 `asyncio.to_thread` 里包了；改 async 要改 190 个测试 | 省微秒级调度，换来全面改造 |
| **连接池自研（60 行）** | 要能讲清获取/归还/探活；用 DBUtils 就没东西可讲 | 无法回答“池怎么实现” |
| **不用迁移工具** | 演示数据无保留价值，`CREATE TABLE IF NOT EXISTS` 足够 | 引入 Alembic 的复杂度，收益为零 |

### 验证（四项，全部真跑）

| 步骤 | 结果 |
|---|---|
| 建单 + 两轮会话写入 | ✅ `T-20261113-0001`；会话 4 条 |
| `docker restart kb-mysql` → 读 | ✅ 工单与 4 条会话全部完好 |
| `docker stop kb-mysql` → 读 | ✅ `stats()` 返回 `{'total': 0, '_error': 'OperationalError'}`，`list()` / `load()` 返回空，**无异常** |
| `docker start` 恢复 | ✅ 数据仍在 |

**全量测试：204 个（190 + 14），0 失败，1 skip**（真库那条需要 `RUN_MYSQL_TESTS=1`）。

### 踩到的四个坑

| # | 坑 | 现象 | 修法 |
|---|---|---|---|
| 1 | **`TEXT` 不能做主键** | 照搬 SQLite 的 `id TEXT PRIMARY KEY` 直接报错 | 全部字符串键改 `VARCHAR(n)` |
| 2 | **`mysqladmin ping` 必须带密码** | MySQL 8 报 Access denied，健康检查永远不过 | `-uroot -p"$MYSQL_ROOT_PASSWORD"` |
| 3 | **`depends_on: mysql` 会拖慢 SQLite 模式** | 启动从 10 秒变 40 秒 | 不写 depends_on，改应用层 `wait_for_db()` 重试 30s |
| 4 | **`TEXT` 不能带 DEFAULT**（8.0.13 前） | `summary TEXT NOT NULL DEFAULT ''` 建表失败 | 去掉 DEFAULT，依赖插入时总有值 |

### 局限（主动写清）

- **没做读写分离**：单实例没有从库。但要能讲清怎么做（见 `docs/KERNEL.md`）
- **没做迁移脚本**：切后端不会搬数据，两边是独立数据集
- **限流状态仍在进程内存**：换成 MySQL 并不解决这个问题（那是另一个坑）
- **单实例 MySQL**：并发建单已用序列表解决（见下节）；但没有主从，单点故障仍在

---

### 并发建单：从 3/20 到 20/20（11/13 补验）

上一版 `_next_id` 用的是「查 tickets 的最大 id + 1」。当时我在讲解里承认了
“并发会撞主键”，但没实测。补验结果比预想的严重：

| 版本 | 20 线程并发结果 |
|---|---|
| 旧（查 max id + 1） | **成功 3 / 20**，17 个 `IntegrityError` |
| 新（序列表 + 行锁） | **20 / 20**，零冲突 |

实际报错：

```
Duplicate entry 'T-20261113-0003' for key 'tickets.PRIMARY'
```

#### 为什么旧实现必撞

**MySQL 的普通 `SELECT` 是快照读（consistent read），不加任何锁。**

```
时刻 T1   20 个事务同时读到最大序号 = 0003
时刻 T2   20 个事务都算出 0004
时刻 T3   第一个插 0004 成功，剩下 19 个全部主键冲突
```

事务在这里**保护不了**任何东西——事务隔离保证的是“看到一致的快照”，
而两个事务看到同一个快照，结果就是算出同一个号。

**SQLite 也有同类问题（2026-12-17 更正）**：旧结论说“SQLite 的写是串行的，
所以查最大号 + 插入天然不会撞”是错的。串行的是写事务，默认 `with conn`
是 deferred transaction，SELECT 时不拿写锁；20 线程实测默认 SQLite 后端只成功
2–5 张，其余撞 `UNIQUE constraint failed: tickets.id`。现在 SQLite 版
`TicketStore.create` 用 `BEGIN IMMEDIATE` 把查最大号 + INSERT 包成写事务
（20/20 成功），不需要 sequences 表。MySQL 仍用下面的序列表 + 行锁。

#### 新实现：序列表 + 行锁

```sql
CREATE TABLE sequences (name VARCHAR(64) PRIMARY KEY, value BIGINT NOT NULL);

INSERT INTO sequences (name, value) VALUES (%s, LAST_INSERT_ID(1))
ON DUPLICATE KEY UPDATE value = LAST_INSERT_ID(value + 1);
SELECT LAST_INSERT_ID();
```

三个关键点：

| 点 | 作用 |
|---|---|
| **`ON DUPLICATE KEY UPDATE`** | 对该行加排他锁，20 个事务在这里**排队** |
| **`LAST_INSERT_ID(expr)`** | MySQL 技巧：把 `expr` 写进连接级计数器并返回它，省一次 `SELECT value` |
| **`LAST_INSERT_ID()` 是连接级** | 必须在同一连接读；事务内同一个 cursor 就是同一条连接 |

#### 一个容易漏的坑：首次取号要和历史对齐

计数器从 0 开始时，第一次取号拿到 `0001`——而库里已经有 `0001`-`0003`（旧版本建的），
**直接撞历史单号**。

所以首次取号前先对齐：

```sql
SELECT COALESCE(MAX(CAST(RIGHT(id, 4) AS UNSIGNED)), 0)
FROM tickets WHERE id LIKE 'T-20261113-%';
```

只在序列表里**没有当天行**时做（一次查询），不是每次建单都扫表。

#### 验证方法

`scripts/verify_mysql_concurrency.py`：

- 用 `threading.Barrier` 让 N 个线程**同时出发**，最大化竞态窗口
- **连接池必须 >= 线程数**（`MYSQL_POOL_SIZE=20`），
  否则请求在池里排队，测到的是“池的串行化”而不是“数据库的竞态”
- 统计：成功数、异常分类、单号去重、库内新增条数

#### 测试

| 测试 | 默认 | `RUN_MYSQL_TESTS=1` |
|---|---|---|
| `test_mysql_ddl_has_sequences_table` | ✅ 跑 | ✅ 跑 |
| `test_sqlite_needs_no_sequence_table` | ✅ 跑 | ✅ 跑 |
| **`test_mysql_concurrent_ticket_ids_unique`**（10 线程） | ⏭ skip | ✅ 跑 |
| `test_mysql_roundtrip` | ⏭ skip | ✅ 跑 |

**默认：17 个测试，0 失败，2 skip；开 `RUN_MYSQL_TESTS=1` 后 17/17 全过。**

---

### 公网更新到 v2（11/13）

**背景**：公网 `47.93.237.92:8000` 还是 11/11 的镜像（14 chunk），本地已经 54。
用户看到“14 chunks · 0 工单”，以为是前端缓存，实际是**公网版本没同步**。

| 地址 | 更新前 | 更新后 |
|---|---|---|
| 本机 | 54 chunks | 54 |
| **公网** | **14 chunks / 0 工单** | **54 chunks / 0 工单** |

#### 验收（六项全 PASS）

| 项 | 结果 |
|---|---|
| 两容器 | ✅ kb-agent / kb-qdrant 均 healthy |
| **`[AUTO_INGEST]`** | ✅ **四条**（清空 collection 后重启） |
| `/health` | ✅ `{"status":"ok","chunks":54,"tickets":0,"sessions":4}` |
| 无口令 `/documents` | ✅ HTTP 401 |
| 带口令 `/documents` | ✅ total=4，合计 54 chunks |
| 首页 / 浏览器渲染 | ✅ 200，31375 bytes；顶部与合计行均为 54 |

`[AUTO_INGEST]` 四条（重启后 20 秒内完成）：

```
[AUTO_INGEST] IT设备与账号管理规范.pdf: 13 chunks
[AUTO_INGEST] 员工手册.pdf: 14 chunks
[AUTO_INGEST] 考勤与休假管理办法.pdf: 13 chunks
[AUTO_INGEST] 费用报销管理办法.pdf: 14 chunks
```

#### 踩到的三个坑

| # | 坑 | 现象 | 修法 |
|---|---|---|---|
| 1 | **`.gitignore` 没排除 `data/corpus`** | archive 带了 4 份 PDF（省了 SCP），但解压后 `data/` 属主变 root | `chown -R 10001:10001 data`（和 11/11 同一个坑） |
| 2 | **`nohup ... &` 阻塞 paramiko** | `exec_command` 等 stdout 关闭，构建客户端读超时；服务端其实在跑 | `out.channel.close()`；并用 `--force-recreate` 补建容器 |
| 3 | **新 compose 的 mysql 会吃垮 2G 服务器** | 直接 `up -d` 会把 mysql 拉起来（~400MB） | `profiles: ["mysql"]`，默认不启动 |

#### 服务器内存（更新后）

```
kb-agent   238 MiB
kb-qdrant   71 MiB
合计       309 MiB / 1613 MiB
```

比 11/11 部署时更低（mysql 未启用）。

#### 顺带澄清：限流要不要改分布式

用户问“用了 MySQL 是不是就要做分布式限流”。**不需要，因果也不成立。**

- 分布式限流的需求来自**多实例部署**，不是“用了什么数据库”
- 本项目是**单容器单 worker**，进程内滑动窗口就是精确的
- 要多实例的话应该用 **Redis**（`INCR` + `EXPIRE`），不是 MySQL——
  限流是每请求路径，MySQL 会把只有 5 个连接的池打满

何时必须改：`uvicorn --workers > 1`、多个 app 容器、需跨重启保留额度。

---

### 本机部署复验（11/13）

改了存储层（新增 pymysql 依赖）后需要重建镜像，顺带把部署四项重新验了一遍。

| 项 | 结果 |
|---|---|
| 镜像构建 | ✅ `kb-agent-app:latest` 1.6 GB，**90 秒**（层缓存命中） |
| 容器 | ✅ `kb-agent` / `kb-qdrant` / `kb-mysql` 全 healthy |
| `[AUTO_INGEST]` | ✅ 四条（用临时 collection 验证） |
| `/health` | ✅ `{"status":"ok","chunks":54,"tickets":8,"sessions":17}` |
| 首页 | ✅ HTTP 200，29.5 KB |

#### 口径修正一：`chunks` 从 14 变 54

`chunks=14` 是 **11/10 的口径**——那时语料只有《员工手册》一份。

11/12 语料扩到 4 份后，正确值是 **54**：

| 文档 | chunk |
|---|---|
| 员工手册 | 14 |
| IT设备与账号管理规范 | 13 |
| 考勤与休假管理办法 | 13 |
| 费用报销管理办法 | 14 |
| **合计** | **54** |

**以后验收一律用 54。** 本文档其他地方的 14 是历史轮次的真实记录（当时确实只有 14），保留不改。

#### 口径修正二：`com.docker.service` 与引擎无关

之前的诊断是“Docker 引擎起不来是因为 `com.docker.service` 是 Stopped”。**本次实测证伪**：

```
com.docker.service   Stopped      ← 确实是停的
docker info          OK 29.5.2    ← 引擎照样工作
三容器              全 healthy
```

**为什么无关**：`com.docker.service` 是 Docker Desktop 的**提权辅助服务**（端口转发、文件共享），
而引擎跑在 WSL 的 `docker-desktop` 发行版里，两者独立。

11/10 那次引擎真的挂了，根因是 WSL 的 vhdx 挂载残留（`WSL_E_USER_VHD_ALREADY_ATTACHED`），
`wsl --shutdown` 才是对症的。**把“相关”当成了“因果”。**

#### 怎么验证 `[AUTO_INGEST]`（已有数据时）

`_auto_ingest` 是幂等的（`count() > 0` 直接返回），所以已有 54 chunk 时**不会打日志**。
三种办法：

| 办法 | 代价 |
|---|---|
| **临时换 collection**（推荐） | 不动现有数据；验证完删临时 collection |
| `docker compose down -v` | **会删数据**，要从头入库 |
| 加一份新 PDF | 会增量入库，但污染语料 |

推荐做法：

```bash
QDRANT_COLLECTION=kb_chunks_verify AUTO_INGEST=true \
  uvicorn app.main:app --port 8001
# 看到四条 [AUTO_INGEST] 后
curl -X DELETE http://127.0.0.1:6333/collections/kb_chunks_verify
```

---
