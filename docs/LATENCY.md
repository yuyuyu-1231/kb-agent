# 延迟归因（L4 细分）

> **历史实验说明（2026-12-19）**：本文是 2026-12-08 的 30 条小样本归因（LLM 97.7% / 工具 1.7%）。当前 12-13 主集（100 条，rescore）为 **P50 3570ms / P95 7090ms，LLM 99.28% / 工具 0.50%**，平均 token 8466；当前值见 `docs/BASELINE.md`。旧数不要当当前。

> 记录一次针对 P95 延迟的归因实验：方法、数据、结论、复现方式。
> 实验日期：2026-12-08　样本：30 条　模型：`deepseek-flash`　向量库：内存版

---

## 0. 为什么做这件事

`docs/BASELINE.md` 的已知问题 #1 是「P95 延迟超过 8s 目标」，但当时只有一个总数，
不知道时间花在 LLM 还是工具上，因此无法决定优化方向。

触发点是一次**错误的优化判断**：

> 原计划参考 MiniMax M4 的 lookahead 预取（MFlashKV 把 KV cache 挪到 SSD，
> 用两层前瞻把索引计算藏在上一层计算后面），给 `read_document_page` 加
> LRU 缓存 + 后台预取。
>
> 实测该工具：486 次历史调用，P50 5ms、P95 11ms、max 19ms，总计 701ms，
> 在 9819ms 的整体 P95 里占 **0.1%**。方案否决。

否决之后才意识到真问题不是「系统慢」，是**「看不见」**：
`tracer.step()` 在 LLM 那一步只传了 `tokens`，`latency_ms` 恒为 0。

---

## 1. 方法

### 1.1 补观测

| 位置 | 改动 |
|---|---|
| `harness/loop.py` | 流式调用前后 `perf_counter` 计时；首 token 到达时间（TTFT）；两处 `tracer.step` 填 `latency_ms` + `extra={"phase": "llm", "ttft_ms": ...}` |
| `harness/loop.py` | `AgentResult` 增加 `llm_ms` / `tool_ms`，工具执行后累加 |
| `app/services/evaluation.py` | `ItemResult` 增加三字段；`aggregate` 增加 LLM/工具占比与 TTFT 分位 |
| `scripts/eval.py` | 赋值新字段；从 trace 取 TTFT；报告 L4 增加三行 |

同时补了 `session_id`（`Tracer` 构造参数 + `finish` 可覆盖）和 `replay_session()`，
使 trace 能按会话聚合 —— 这是后续做记忆提炼的前提，与本次归因同批完成。

### 1.2 为什么单独记 TTFT

同样 8 秒延迟，两种病的处方完全不同：

| 表现 | 诊断方向 |
|---|---|
| TTFT 8 秒 | 网络、限流、输入过长、prefill 慢 |
| TTFT 0.5 秒 + 生成 7.5 秒 | `max_tokens` 太大、提示词啰嗦、输出无节制 |

只有一个总数时，这两者无法区分。

### 1.3 闭合校验

`latency_ms` 是总壁钟时间，`llm_ms + tool_ms` 是它的主要构成。
差额来自 `context.fit`、guard 检查、序列化等固定开销。

**差额占比本身就是观测质量的指标**：如果某处漏计，这个比例会明显变大。

---

## 2. 结果

### 2.1 总体归因

```
总延迟        126864 ms   100%
├─ LLM        123953 ms   97.7%
├─ 工具         2127 ms    1.7%
└─ 其他          784 ms    0.6%
```

| 指标 | 值 |
|---|---|
| 延迟 P50 / P95 | 3510 / 7840 ms |
| TTFT P50 / P95 | 816 / 2110 ms |
| 平均步数 | 2.37 |
| 单步 LLM 均值 | 1746 ms |
| 闭合校验误差 | **0.6%** |

### 2.2 按步数分组

| 步数 | 题数 | 平均延迟 | 平均 LLM | 平均工具 | 平均 TTFT | 平均 token |
|---|---|---|---|---|---|---|
| 2 | 20 | 3010 ms | 2925 ms | 62 ms | 854 ms | 4837 |
| 3 | 9 | 6554 ms | 6438 ms | 84 ms | 1309 ms | 9148 |
| 4 | 1 | 7682 ms | 7511 ms | 125 ms | 1935 ms | 16831 |

### 2.3 结论

**① 工具层不是瓶颈。**

1.7%，且其中大部分是 `search_knowledge`。优化工具（预取、缓存、加速）的收益上限就是 1.7%。

**② 延迟随步数超线性增长。**

步数 2→3（+50%），延迟 +118%，token +89%。
原因：第 N 步的 prompt 包含前 N-1 步的全部历史，prefill 成本随步数递增。

\[
\text{总延迟} \approx \sum_{i=1}^{N}\left(\text{prefill}(i) + \text{decode}(i)\right), \quad \text{prefill}(i) \propto i
\]

TTFT 也在涨（854 → 1309 → 1935），同样是因为 prompt 变长。

**③ 优化优先级重排。**

| 方向 | 收益模型 | 量级 |
|---|---|---|
| 减少步数（3 步压到 2 步） | 断崖式 | 该类题约 −54% |
| 优化单次调用（更快的模型 / 压缩 prompt） | 线性 | −30% |
| 优化工具 | 几乎为零 | −1.7% |

### 2.4 补充：上下文峰值（2026-12-08 初版，2026-12-10 修订）

补耗时归因时发现另一个盲区：**trace 只在 `trimmed=True` 时写一行 `[context]`**，
那些「没超预算、但已经在退化区间里跑」的样本一条都不留 ——
后者恰恰是 context rot 的高发区。

所以补了 `max_context_tokens`，取的是 `FitResult.original_tokens`（**裁前**值）。
如果用 `estimated_tokens`（裁后），值会被压回预算以内，就失去了
「模型本来面对多长上下文」的意义。

#### 初版的归因（结论对，但归因不完整）

初版写的是：

> **结论一：在 100 条评估集上，四级裁剪是纯防御性代码。**
> 单轮题的峰值中位数 1268，距 `budget=30000` 差 23 倍。
> 这意味着那套带详细注释的四级策略，在评估集路径上从未被执行过。
>
> **结论二：真正的问题在长对话场景。**
> 12 轮时上下文已经到 27592（进入退化区间），但因为没碰到 30000 的线，系统不做任何动作。

这两条结论本身是对的，但**归因是错的**：它把“峰值低”当成了“策略好”，
把“没触发”当成了“预算定高了”。后来逐行核实代码才发现两个真正的原因 ——
**根本没有轮到预算这道防线**。

---

#### 原因一：`keep_turns=10` 在写入时就锁死了上限

**证据链：**

| 位置 | 内容 |
|---|---|
| `harness/memory.py:65` | `def __init__(self, db_path, keep_turns: int = 10)` —— 默认值 10 |
| `harness/memory.py:231-233` | `_trim()`：`if len(turns) <= self.keep_turns: return history`，否则只取 `turns[-keep_turns:]` |
| `app/infra/db_stores.py:522` | `return MySQLSessionMemory(backend, keep_turns=10)` —— MySQL 分支**显式写死 10** |
| `app/infra/db_stores.py:523` | `return SessionMemory(settings.sqlite_path)` —— SQLite 分支用默认值（也是 10） |
| `app/main.py:184` | `memory = build_memory(settings, db_backend)` —— 线上走这条 |
| `app/core/config.py` | **没有 keep_turns 字段**（全文 grep 无匹配） |

最后一行是关键：**这个值既不在 .env 里，也不在 settings 里。想改只能改代码。**

**机制：** 第 11 轮开始时，`SessionMemory.load()` 只返回第 2~10 轮，
第 1 轮已经被 `_trim()` 丢掉。所以上下文不是“线性增长”，而是**收敛在 10 轮这个稳态上**。

**两道防线的顺序被颠倒了：**

```
第 1 道（SessionMemory._trim）   10 轮          ← 一直在触发
第 2 道（ContextManager.fit）    30000 token    ← 永远轮不到
```

第 1 道比第 2 道严格得多。上游小闸门一直开着，下游泄洪道根本见不到水。

#### 原因二：评估脚本根本没接会话记忆

**证据链：**

| 位置 | 内容 |
|---|---|
| `scripts/eval.py:660-668` | `AgentLoop(llm=..., registry=..., system_prompt=..., trace_dir=..., artifact_dir=..., max_steps=..., token_budget=...)` —— **没有 `memory=`** |
| `scripts/eval.py:171` | `session_id=f"eval_{item['id']}_r{run_index}"` —— 每题一个独立会话 |
| `app/main.py:257` | `memory=memory,` —— 线上是传了的 |

所以评估跑的是「无记忆 + 每题独立会话」路径，**和线上不是同一条代码路径**。
它能测出单轮质量、检索、引用，但测不出：

1. 上下文累积导致的退化
2. 滑窗丢掉第 1 轮约束后的指代消解失败
3. 会话记忆读写本身的 bug

#### 实测：多轮确实会涨，但涨不到预算线

2026-12-10 实测（同一 `session_id` 连问 5 轮，`deepseek-flash`，内存向量库，
脚本已清理；数据为该脚本的标准输出）：

| 轮 | max_ctx | 本轮增量 | steps | 延迟 |
|---|---|---|---|---|
| 1 | 1766 | — | 3 | 5594 ms |
| 2 | 2678 | +912 | 2 | 3880 ms |
| 3 | 2839 | +161 | 2 | 5964 ms |
| 4 | 4212 | +1373 | 2 | 3319 ms |
| 5 | **4594** | +382 | 2 | 2706 ms |

平均每轮 +707 token。按线性外推：

- 10 轮（`keep_turns` 上限）≈ **8~9K token**
- 到达 30000 需要约 **40 轮**，但第 11 轮起就被 `_trim` 丢掉了

**所以 `budget=30000` 在 `keep_turns=10` 的前提下永远够不到。**
这不是“预算定得保守”，是“另一道门比它窄三倍”。

#### 修正后的结论

| 初版结论 | 修订后 |
|---|---|
| 四级裁剪在评估集上从未触发 | ✅ 成立，但原因是**评估无记忆 + 每题独立会话**，不是“策略好” |
| 长对话 12 轮 27592 未触发 | ⚠️ 需要补充：那 27592 是 **`keep_turns=10` 之后**的 10 轮总量；若 `keep_turns` 更大，这个数会继续涨 |
| 建议调预算阈值 | ❌ **完全撤回**：预算不是瓶颈，`keep_turns` 才是 |

**新的判断：真正的可调参数是 `keep_turns`，不是 `budget`。**
而且它现在硬编码在代码里，连 `.env` 都改不了 —— 这才是需要先解决的事。

**和外部文献的关系**：OpenRouter 那组 context rot 实测
（跨会话计数题在约 20K token 时掉到 67%、80K 掉到 40%）
**在本项目的单轮评估集上不适用** —— 上下文差一个数量级。
只有在长对话场景才需要拿它做参照。引用时要注意这个边界，
不要把「20K 开始退化」当成普适结论。

**改进方案**单独记录，不在仓库内。

---

## 3. 已知限制

| # | 限制 | 影响 |
|---|---|---|
| 1 | 30 条样本，非全量 100 条 | 归因比例稳定（闭合误差 0.6%），但分位数精度有限 |
| 2 | 使用 `VECTOR_BACKEND=memory` | 与 Qdrant（HNSW 近似检索）有精度差异；本次 Qdrant 服务未启动 |
| 3 | 单次运行，无方差 | 各指标不能当稳定性结论，`docs/STABILITY.md` 有重复实验口径 |
| 4 | `ttft_ms` 对「直接返回 tool_calls」的轮次为 `None` | 评估侧已跳过，取第一条真正吐字的 LLM 步骤 |

---

## 4. 复现

```bash
# Qdrant 未启动时用内存向量库（进程内，不用 Docker）
VECTOR_BACKEND=memory python scripts/eval.py --limit 30

# 报告落在 data/reports/{时间戳}-main.json / .md
# L4 段会输出：其中 LLM / 其中工具 / TTFT P50/P95
```

PowerShell 写法：

```powershell
$env:VECTOR_BACKEND="memory"
.\.venv\Scripts\python.exe scripts\eval.py --limit 30
```

---

## 5. 后续（按数据排的优先级）

| 优先级 | 动作 | 依据 |
|---|---|---|
| P0 | 拆 9 道 3 步题：**第 3 步在做什么** | 3 步题延迟是 2 步题的 2.2 倍；从历史 trace 看多是第二次检索 |
| P1 | 检查 `search_knowledge` 是否被重复调用（同 query 或近义 query） | 历史 5406 次检索 / 576 次 run ≈ 每题 1.8 次 |
| P2 | 提示词加「一次检索足够时不要重复检索」，A/B 验证不伤召回 | 成本低，但需盯关键点覆盖 |
| ❌ 不做 | 预取、工具加速 | 已被数据否决（1.7%） |

---

## 6. 两项改进的实施结果（2026-12-10）

前面 2.4 节确认了「`keep_turns` 才是上限」之后，做了两件事：
补一条多轮评估路径（验证 `keep_turns` 的真实影响），
再给工单加一份上下文快照（客服接手时看）。

### 6.1 多轮记忆评估：`scripts/eval_multiturn.py`

**为什么要新脚本**：`scripts/eval.py` 刻意每题独立 session、不接 `memory`，
保证单题可复现；副作用是 `keep_turns` / 滑窗 / 指代消解全部测不到。
新脚本正好相反：同一个 session 跑固定 13 轮，
第 1 轮埋两个锚点（工号 `A001`、主题「年假」），第 11/12/13 轮只问旧信息。

**判定口径的三次修正**（都是被实测反例逗出来的）：

| 版本 | 做法 | 被什么反例推翻 |
|---|---|---|
| v1 | 全文子串匹配 | 第 12 轮答「您最开始问的是病假…（解释里提到年假）」→ 假阳性 |
| v2 | 只扫开头 60 字 + 禁忌词 | `keep_turns=20` 时答对但后文列举提到「病假」→ 假阴性 |
| **v3** | **只取第一句 + 否定词检测 + 禁忌词** | 第 13 轮「更正：…工号 A001 是错误的」→ 假阳性被拦下 |

**实测（2026-12-10，`VECTOR_BACKEND=memory`，`deepseek-flash`，13 轮 × 2 组）**：

| 组 | 探针命中 | 峰值上下文 | 总 token | P50 | P95 |
|---|---|---|---|---|---|
| `keep_turns=10` | **1/3** | 6672 | 149373 | 5384 ms | 10328 ms |
| `keep_turns=20` | **3/3** | 8331 | 139738 | 4626 ms | 8534 ms |

三个探针的逐轮对照：

| 轮次 | 问题 | keep_turns=10 | keep_turns=20 |
|---|---|---|---|
| 11 | 我的工号是多少？ | HIT（答 A001） | HIT |
| 12 | 我最开始问的是哪个假期？ | **MISS**（答「病假」） | **HIT**（答「年假」） |
| 13 | 再确认一次，我的工号是？ | **MISS**（「你从未提供过工号」） | **HIT**（答 A001） |

**结论**：`keep_turns=10` 的记忆边界在第 11~12 轮之间。
第 11 轮还能看到第 1 轮（正好 10 轮），第 12 轮就丢了。
这直接验证了 2.4 节的推断。

**一个意外发现**：`keep_turns=10` 组第 13 轮不但说「没有工号」，
还主动更正「我上一条回复中的 A001 是我编的」。
**记忆丢失不只是少答，还会让模型把自己之前的正确回答当成幻觉。**

### 6.2 工单上下文快照

**问题**：工单表原本只有标题、分类、优先级。客服接手时看不到用户前面聊过什么。

**改动**：

| 文件 | 改了什么 |
|---|---|
| `app/services/ticket.py` | `tickets` 表加 `context_summary` 列（含老库 `ALTER TABLE` 迁移）；`create()` 加参数；新增 `update_context()` |
| `harness/loop.py` | 新增 `on_ticket_created` 回调；建单成功后异步触发（`_spawn_ticket_context`） |
| `app/main.py` | 注册 `_backfill_ticket_context`：取记忆 → LLM 压成 3-5 行 → 写回工单 |
| `app/api/tickets.py`（新建） | `GET /tickets/{ticket_id}`，把 `context_summary` 读出来 |

**为什么摘要放在 loop 层而不是工具层**：
`create_ticket(title, category, priority)` 的签名里没有 `session_id`，
模型也不知道它。工具层拿不到会话身份，自然也取不到历史。
loop 层是唯一同时拥有 `ticket_id` 和 `session_id` 的地方。

**为什么异步**：摘要要调一次 LLM，同步做会把建单路径（本就 8.5s）再拖 2-3 秒。
摘要是辅助信息，晚几秒生成不影响工单可用性。
回填失败（进程退出、LLM 超时）时工单仍然可用，只是少了上下文。

**实测（2026-12-10，两轮对话后建单）**：

```
第 1 轮  stop=answered         ticket=None
第 2 轮  stop=ticket_created   ticket=T-20261210-0001

工单号         : T-20261210-0001
session_id     : 'ctx-verify'
标题           : 查询工号 A001（张三）年假剩余天数
------------------------------------------------------------------------
context_summary（回填）:
1. 用户：张三，工号 A001。
2. 诉求：查询年假天数。
3. 已确认事实：年假天数按累计工作年限确定，不是仅按本公司司龄确定。
4. 未解决点：张三的累计工作年限未确认，具体年假天数尚未确定。
```

**四类信息都在**：用户身份、诉求、已确认事实、未解决点。
这正是客服接手时需要先看的东西。

#### 修复记录（2026-12-10，CodeReview 之后）

**上面那次实测是「两轮对话后建单」，它掩盖了一个致命缺陷。**

**缺陷**：首轮建单时 `context_summary` 恒为空。

**原因**：回调原本在 `create_ticket` 工具返回处就 `create_task`，
而本轮的 user/assistant 要等 `finally` 里的 `_remember` 才落盘。
后台任务先读 memory，拿到的是「上一轮为止」的历史；
首轮建单时 `load()` 直接返回空列表，`if not history: return` 直接退出。
而系统提示词要求「检索 2 次无果才建单」—— 这基本都发生在第一轮。

**实测对照**：

| | 输出 |
|---|---|
| 修复前 | `[backfill] memory.load 返回 0 条消息` → `context_summary 长度: 0` |
| 修复后 | `[backfill] memory.load 返回 2 条消息` → `已写回 110 字` |

**修法**：把触发点从工具返回处移到 `finally` 的 `_remember` 之后。
`ticket_id` 本来就在那个作用域里，所以只是挪了几行。
仍然不 await，所以建单延迟不变。

**同批修的其他问题**（全部来自 CodeReview）：

| # | 问题 | 修法 |
|---|---|---|
| 1 | `MySQLTicketStore` 没有 `update_context`，DDL 里也没这一列 | 补齐三处（DDL / create 参数 / update_context） |
| 2 | `GET /tickets/{id}` 返回 `session_id` | 删掉该字段。工单号可枚举 + 全站共享口令 = 可越权拉取他人对话 |
| 3 | lifespan 退出不 drain 后台任务，先 `llm.aclose()` | 新增 `AgentLoop.aclose()`，在关 llm **之前**调用 |
| 4 | 摘要任务无超时，LLM 重试下最坏可挂 6 分钟 | `asyncio.wait_for(..., timeout=20)` |
| 5 | `ALTER TABLE` 在多 worker 启动时撞 `duplicate column` | 捕获 `sqlite3.OperationalError` 并忽略；`ddl_tickets()` 同步补列 |
| 6 | `except Exception: pass` 完全静默 | 改为打 `[WARN]`；`_on_bg_task_done` 也把异常打出来 |
| 7 | 新测试只测「回调被触发」，没测首轮回填 | 新增 `test_ticket_callback_sees_current_turn`，断言回调读到 2 条历史 |

**教训**：264 个测试全绿的情况下，第一个缺陷活着。原因是三条：
验证只测了两轮场景、`except` 没有任何日志、测试只验证「回调被调」而不验证回调「看到了什么」。

### 6.3 测试与代价

| 项 | 结果 |
|---|---|
| 相关单测（ticket + loop + api） | 78 passed |
| 全量 | **264 passed, 5 skipped** |
| 建单延迟 | 未变（摘要异步），但多一次后台 LLM 调用 |
| 新增 token 成本 | 每次建单约 1 次摘要调用（输入 ≤6 轮 × 200 字） |

**没有覆盖到的**：`app/main.py` 里的回调是 lifespan 内的闭包，
无法在单测里直接调用。验证脚本复制了同一段逻辑，
这意味着**两处实现存在漂移风险**（改了一处忘了另一处）。
彻底解决需要把回填逻辑抽成模块级函数——本次未做，避免改动过大。
