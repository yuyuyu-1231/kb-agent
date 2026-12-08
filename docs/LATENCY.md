# 延迟归因（L4 细分）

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
