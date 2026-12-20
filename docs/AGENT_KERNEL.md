# Agent 内核：ReAct 循环、四级裁剪、熔断与断连收口

> 对应代码：`harness/loop.py`、`harness/context.py`、`harness/guard.py`、`harness/trace.py`、`harness/memory.py`
> 复现：
> ```bash
> python -m pytest tests/test_harness_loop.py tests/test_harness_context.py tests/test_harness_guard.py -q
> python scripts/test_breaker.py          # 三条熔断路径
> python scripts/test_long_conversation.py # 12 轮裁剪实测
> python scripts/test_disconnect_real.py   # 真 HTTP 断连
> ```
> 实测日期：2026-11-19（234 passed / 5 skipped）

---

## 0. 一句话结论

这个内核只有四件事：**调模型、裁上下文、拦失控、收口**。

它不依赖 LangChain / LangGraph / AutoGen，只依赖一个 `LLMClient` 协议，
所以 234 个测试可以全部脱网跑。最值得说明的不是"我写了个 Agent"，
而是**"我知道每一步为什么这么写，以及不这么写会坏在哪"**。

---

## 1. 原理讲解

### 1.1 主循环：一个 while + 四个检查点

`run_stream()` 是唯一实现，骨架就是：

```python
while True:
    fit = self.context.fit(messages)      # ① 裁到预算内
    decision = guard.check(used_tokens)   # ② 轮数 + 预算
    if not decision.allowed:
        stop_reason = decision.reason
        break
    async for delta in self.llm.chat_stream(messages, self.registry.schemas()):
        ...                               # ③ 流式收 token / tool_calls
    if not response.tool_calls:           # ④ 没有工具调用 = 收敛
        answer = response.content
        break
    messages.append(self._assistant_message(response))
    for tool_call in response.tool_calls:
        guard.check_action(...)           # ⑤ 重复动作
        yield AgentEvent("tool_call", ...)
        result = await self.registry.call(...)
        messages.append({"role": "tool", ...})
    guard.begin_step()                    # ⑥ 一轮结束才计步
```

四个容易讲错的细节：

**① 裁剪发生在每次调模型之前，不是请求入口。**
因为一轮工具调用会把新的 observation 加进 messages，
上下文是在循环里长出来的，不是一开始就固定的。

**② `used_tokens` 用的是 API 返回的真实 usage，不是估算值。**

```python
used_tokens += response.total_tokens   # prompt + completion
```

而 `fit.estimated_tokens` 是"这次请求的上下文有多大"。
两者语义不同，不能混用 —— 混用会把"上下文本身就很长"误判成"预算耗尽"。
实测：`token_budget=50` 时光 system prompt 就 400 token，
第 0 轮就熔断，模型一次都没被调用。这个坑有测试守着。

**③ 步数在工具批次结束后才 +1。**
`steps` 统计的是**模型调用轮数**，不是工具调用个数。
一次返回 3 个 tool_calls 仍然只算 1 步 —— 否则 `max_steps` 会被并行工具调用放大。

**④ 收敛条件是"没有 tool_calls"，不是"有 content"。**
模型可能一边输出文字一边调工具（"我先查一下" + tool_calls）。
只要有 tool_calls 就必须执行，不能拿 content 当最终答案。

### 1.2 为什么 `run()` 只是 `run_stream()` 的收集器

```python
async def run(self, question, session_id=""):
    result = None
    async for event in self.run_stream(question, session_id):
        if event.type == "done":
            result = event.data["result"]
    if result is None:
        raise RuntimeError("run_stream 未产出 done 事件")
    return result
```

线上 API 跑的是 `run_stream`（SSE 逐 token 推送）。
如果 `run` 自成一套实现，测试覆盖的就是**一段线上不会执行的代码** ——
"测试通过"不再等于"线上能跑"。所以逻辑只写一遍。

### 1.3 消息从哪来：system + 记忆 + 当前问题

```python
messages = []
if self.system_prompt:
    messages.append({"role": "system", "content": self.system_prompt})
if self.memory and session_id:
    history = await asyncio.to_thread(self.memory.load, session_id)
    messages.extend(history)
messages.append({"role": "user", "content": question})
```

- 记忆是同步 SQLite，用 `to_thread` 丢线程池，不阻塞事件循环；
- `session_id` 为空时不读记忆（脚本/评估用）；
- 历史只保留最近 10 轮（`SessionMemory.keep_turns`），裁剪器再按预算二次裁。

### 1.4 一轮工具调用的完整时序

以一次 `search_knowledge` 为例：

```
模型返回 tool_calls
  → yield AgentEvent("tool_call")       前端立刻显示"正在检索"
  → guard.check_action()                重复动作熔断
  → registry.call()                     参数校验/超时/异常 → ToolResult
  → spec.citation_aware ?
       是 → 给每条 chunk 分配全局编号，yield citation
  → messages.append(role=tool)
  → tracer.step(...)                    工具名/参数/耗时/observation 落 trace
  → spec.result_kind == "ticket" ?
       是 → 提取 ticket_id
```

**引用编号为什么全局稳定**：用 `(doc_id, chunk_index)` 做 key，
第一次出现分配编号，之后复用。否则模型第二轮写 `[2]`，
最终 citations 里的 `[2]` 已经是另一条 chunk，页码对不上。
这个 bug 实测出现过（问"试用期能休年假吗"时 `[2]` 指到了封面）。

**为什么工具失败不抛异常**：`ToolRegistry.call` 把所有失败收敛成
`ToolResult(ok=False, error=...)`，再由 loop 写进 `role=tool` 消息。
模型下一轮能看到"参数错了/超时了"，自己换参数或换工具。
这是 Agent 自愈的来源，也是它和"脚本调函数"的本质区别。

### 1.5 四级上下文裁剪：按"信息损失"排序，不按编号

`ContextManager.fit()` 先估算，未超预算就**原样返回同一个对象**（零开销）：

```python
original = self.estimate(messages)
if original <= self.budget:
    return FitResult(messages, original, original, False)
working = [dict(m) for m in messages]   # 浅拷贝，不改调用方对象
```

超了才逐级裁，每级裁完都重新估算，够了就立刻返回：

| 级别 | 动作 | 损失 | 为什么排这个位置 |
|---|---|---|---|
| 1 | 截断超长工具结果（2000 字符 + 标记） | 无损/可感知 | 模型知道被截了，可以改用 `read_document_page` |
| 2 | 检索结果 top3 → top1 | 低损 | 检索结果可重新检索，是全链路唯一"可再生"的内容 |
| 3 | 历史滑窗（保留最近 3 轮） | 中损 | 丢了影响指代消解（"那病假呢"的"那"） |
| 4 | 省略最早的 observation | 兜底 | 只替换 content，不删消息 |

**顺序不能反**：先丢可再生的，后丢不可再生的。
反过来的话，为了省 token 先把历史砍了，模型就不知道"那"指什么，
答案会答非所问，而检索结果明明可以重查。

#### 一级：截断超长工具结果

```python
msg["content"] = (
    content[: self.tool_result_max_chars]
    + f"\n[truncated, 原始 {original_len} 字符]"
)
```

标记不能省。模型如果不知道自己看到的是残片，会基于半截信息
给出**自信的错误答案**；打了标记它才有机会去读原文。

**但 JSON 数组例外**（写这份文档时发现并修掉的真 bug）：

```python
if content.lstrip().startswith("[") and parse_retrieval_content(content) is not None:
    continue   # 检索结果交给二级，按条数丢，不按字符切
```

原因：把 JSON 截断后它就是非法 JSON，二级的 `json.loads` 直接失败，
整条降级链路断掉。默认 2000 字符下，8 条 chunk 的检索结果**必然**触发。

#### 二级：检索结果按相关度降级

```python
data = parse_retrieval_content(content)   # 容忍尾部已有裁剪标记
if data is None or len(data) <= keep:
    continue
msg["content"] = json.dumps(data[:keep], ensure_ascii=False) \
    + "\n[已按相关度丢弃 N 条低分片段]"
```

`retrieval_keep_steps=(3, 1)` 是两步：先 top3，不够再 top1。
这里也有一个同源 bug：第一次裁剪把标记拼在 JSON 后面，
第二次 `json.loads` 失败，(3, 1) 退化成只做 top3。
修法是 `parse_retrieval_content()` 先按标记切掉尾巴再解析。

**为什么不按字符截检索结果**：截断会让高分 chunk 只剩半句，
而低分 chunk 完整保留 —— 这是反向优化。按条数丢才是"保留最高分的完整内容"。

#### 三级：历史滑窗，必须以 user 为边界

```python
turns = split_into_turns(messages)
kept = [msg for turn in turns[-keep_recent_turns:] for msg in turn]
```

`split_into_turns` 只用 `role == "user"` 作为切分点：

```
[user, assistant(tool_calls), tool, assistant]   ← 一轮，不可拆
```

如果按消息条数切，很可能把 `assistant(tool_calls)` 和它的 `tool` 消息拆开，
下一次请求直接 **400**（协议要求每个 tool_call_id 都有回应）。

#### 四级：兜底只替换内容，不删消息

```python
if isinstance(content, str) and len(content) > 200:
    msg["content"] = "[已省略：上下文预算不足]"
```

最多替换 3 条。**绝不能删消息** —— 删了配对就断，原因同上。
这是很多人做裁剪时踩的坑：省 token 最直接的做法是删旧消息，
但 OpenAI 协议的 messages 是结构化对话，不是纯文本。

### 1.6 token 预算与三重熔断

#### 为什么不用 tiktoken

DeepSeek 的 tokenizer 不公开，cl100k/o200k 只是近似。
这里用「中文 1.0 / 其他 0.3」粗估：

```python
tokens = ceil(中文字符数 * 1.0 + 其他字符数 * 0.3)
每条消息额外 +4（role、分隔符等协议开销）
tool_calls 的 name 和 arguments 也要计入
```

精确值只能从 API 的 `usage.prompt_tokens` 拿，而拿到时钱已经花了。
评估阶段用真实 usage 反推校准系数 —— **比装一个不准的 tokenizer 更诚实**。

#### 三重熔断各管什么

| 熔断 | 触发条件 | 防的是什么 |
|---|---|---|
| `max_steps` | `steps >= max_steps`（默认 6） | 停不下来 |
| `token_budget` | `used_tokens >= budget`（默认 30000） | 成本失控 |
| `repeat_detection` | 连续第 2 次相同 (tool, args) | 原地打转 |

```python
def check(self, used_tokens=0):
    decision = self.check_step()
    if not decision.allowed:
        return decision
    return self.check_budget(used_tokens)
```

注意 `>=`：预算 1000 时，`999` 放行、`1000` 熔断（有单测锁边界）。
`check()` 在**每次调模型之前**执行，所以最多调用 `max_steps` 次模型。

#### 动作指纹：为什么要排序参数、为什么只取 16 位

```python
payload = tool + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
return hashlib.sha256(payload.encode()).hexdigest()[:16]
```

- **排序**：`{"a":1,"b":2}` 和 `{"b":2,"a":1}` 是同一组参数，不排序会漏检；
- **哈希**：参数里可能带整页文档内容，存原文占内存；
- **16 位十六进制**（64 bit）：碰撞概率 2^-64，实际项目可忽略，且 trace 里可读。

`repeat_threshold=2` 的语义：第 1 次放行并记指纹，第 2 次**完全相同**就熔断。
为什么不允许重试一次：工具是确定性的，同样输入必然同样输出；
重复调用只可能是模型没读到上一次结果，或陷入了错误推理。

#### 熔断后为什么要补占位消息

如果一批返回 2 个 tool_calls，第 1 个执行、第 2 个被熔断拦下，
messages 里就会有一个**没有对应 tool 消息的 tool_call_id**。
下次请求直接 400：

```
An assistant message with 'tool_calls' must be followed by tool messages
responding to each 'tool_call_id'.
```

`_pad_skipped_tool_calls` 给未执行的调用补一条
`{"error": "已熔断，本次工具调用未执行"}`，实测 21 token（26 字符 + 4 开销），换协议合法性。

### 1.7 任务恢复与断连收口

#### 断连抛的到底是什么异常

实测下来 HTTP 断连走的是 `asyncio.CancelledError`，不是 `GeneratorExit`：

```python
except (GeneratorExit, asyncio.CancelledError):
    cancelled = True
    raise          # 必须重新抛
```

- 主动 `aclose()` → `GeneratorExit`；
- Starlette 取消 task → `CancelledError`；
- 两者都是 `BaseException` 子类，不会被上面的 `except Exception` 吃掉。

**必须重新抛**：吞掉 `CancelledError` 会让 asyncio 以为任务拒绝取消，
从此再也不会被取消；吞掉 `GeneratorExit` 会让生成器无法正确关闭。

#### 为什么收口放在 `finally`

正常结束 / 异常 / 客户端断开，三种情况都要执行。
以前放在循环后面，用户一关页面，trace 和记忆就全丢了。

`finally` 里做六件事：

1. `elapsed_ms` 计时；
2. `cancelled` 时把 `stop_reason` 改成 `CANCELLED`；
3. 有半截输出就用半截（`answer = partial_text`），没有才用降级文案；
4. `tracer.finish(...)` 落 trace（失败也吞掉）；
5. 写记忆（`ANSWERED / TICKET_CREATED / CANCELLED` 三种才写）；
6. 用 `citation_registry.referenced_by(answer)` 过滤引用，构造 `AgentResult`。

正常路径最后 `yield done`；cancelled 时不 yield（客户端已经断了）。

#### 为什么 `partial_text` 要在循环外累积

```python
partial_text = ""
...
if delta.content:
    text_parts.append(delta.content)
    partial_text += delta.content
```

中断发生时 `answer` 还没被赋值（它在一轮收敛时才赋值）。
不在循环外累积的话，`finally` 里的"已保留已生成的部分"就是一句假话。

#### 为什么记忆写入要 `asyncio.shield`

task 被 cancel 后，任务内**任何 await 都会立即再抛 `CancelledError`**。
不加 shield，`_remember` 里的 `await asyncio.to_thread(...)` 根本跑不完，
记忆照样丢。shield 让内部协程在后台继续，外层立即拿到取消信号：

```python
await asyncio.shield(self._remember(session_id, question, content))
```

#### 为什么中断的答案必须打标记

实测断在 2 个字，存的是"我先"。下一轮模型看到
`assistant: "我先"` 会以为上一轮没说完，**接着往下写**：

```
我先说一下年假天数……（用户问的却是报销）
```

加了 `[本轮回答因连接中断而未完成，以上内容不完整]`，
模型至少知道"这个话题没答完"，要么重答，要么主动确认。

---

## 2. 实现地图

| 文件 | 职责 | 关键函数 |
|---|---|---|
| `harness/loop.py` | ReAct 主循环、事件流、引用编号、收口 | `run_stream` / `run` / `_step_extra` |
| `harness/context.py` | token 估算、四级裁剪、轮次切分 | `estimate_messages` / `fit` / `parse_retrieval_content` |
| `harness/guard.py` | 三重熔断、动作指纹 | `check` / `check_action` / `make_action_fingerprint` |
| `harness/trace.py` | JSONL 摘要 + artifact 全文、回放 | `Tracer.step` / `finish` / `replay` |
| `harness/memory.py` | 会话记忆（SQLite，10 轮滑窗） | `SessionMemory.append` / `load` |
| `harness/tools.py` | 工具注册、Schema 反射、失败收敛 | `ToolRegistry.call` |
| `app/api/qa.py` | SSE 协议转换 | `_sse` / `ask_stream` |

依赖方向：`app/*` 依赖 `harness/*`，`harness/*` 不 import 任何 `app/*`。
所以内核可以脱离 FastAPI/Qdrant/DeepSeek 单测。

---

## 3. 实测数字

### 3.1 token 估算（单测口径）

| 输入 | 估算 | 说明 |
|---|---|---|
| `"你好世界"` | 4 | 4 个汉字 × 1.0 |
| `"abcdefghij"` | 3 | 10 字符 × 0.3 = 3 |
| 5000 个 ASCII 字符 | 1500 | 5000 × 0.3 |
| 每条消息固定开销 | +4 | role / 分隔符 |
| 熔断占位消息 | 21 | 26 字符 + 4 开销 |

### 3.2 四级裁剪：同一份对话，不同预算

构造：5 轮对话，每轮 1 个 `search_knowledge` 返回 8 条 chunk
（每条约 300 字），加 system prompt。

| 预算 | 裁剪前 | 裁剪后 | 触发的动作 |
|---|---|---|---|
| 30000 | 13237 | 13237 | 无 |
| 12000 | 13237 | 5367 | 二级 top3 |
| 4000 | 13237 | 2197 | 二级 top3 → top1 |
| 2000 | 13237 | 1248 | top3 → top1 → 三级丢最早 3 轮 |
| 1000 | 13237 | 285 | top3 → top1 → 滑窗 → 四级省略 3 条 |

单条超长非 JSON 结果（`read_document_page` 返回 5000 字符）：

| 预算 | 裁剪前 | 裁剪后 | 动作 |
|---|---|---|---|
| 1200 | 1534 | 644 | 一级截断到 2024 字符（2000 + 标记） |

### 3.3 长对话真跑（`docs/LONG_CONVERSATION.md`，12 轮真实模型）

| 阶段 | 预算 | 峰值 token | 首次裁剪 | 工具截断 | 末轮记忆 |
|---|---|---|---|---|---|
| A | 30000 | 27592 | 未触发 | 0 轮 | 记得第 1 轮 |
| B | 6000 | 16101 | 第 1 轮 | 12 轮 | 记得第 1 轮 |

结论：裁剪代码是同一份，6000 预算下 12 轮**每轮都触发**，
但末轮仍能总结第 1 轮的假期规则 —— 裁剪没有把关键信息裁没。

> 该报告记录于 2026-11-10（一级裁剪会截断检索结果的版本）。
> 写本文档时修了两处裁剪 bug，之后检索结果改走二级**按条降级**，
> 不再按字符截断；6000 预算下仍会触发，但动作名从「截断」变成「降级」。

### 3.4 三重熔断真跑（`docs/BREAKER.md`）

| 场景 | stop_reason | 步数 | 降级文案 |
|---|---|---|---|
| 重复动作 | `loop_detected` | 1 | 有 |
| 轮数超限（max_steps=3） | `max_steps` | 3 | 有 |
| 预算耗尽 | `budget_exhausted` | 1 | 有 |
| 批次中间熔断 | — | — | 补 1 条占位消息，id 正确 |

50 条真实评估里 `loop_detected` 出现 **0 次** —— 熔断是兜底，不是常态。

### 3.5 真 HTTP 断连（`docs/DISCONNECT_REAL.md`）

| 检查项 | 实测 |
|---|---|
| 停止时已输出 | 43 字 |
| trace stop_reason | `cancelled` |
| 记忆条数 | 2（user + assistant） |
| 是否带中断标记 | 是 |
| 第二轮换话题答案长度 | 416 字 |
| 第二轮是否续写上一轮 | 否 |

### 3.6 评估口径（README）

当前主集基线（2026-12-13 14:07，6 份 / 33 页 / 88 chunk；2026-12-17 统一口径重算）：P50 3.57s / P95 7.09s，平均 token 8466，100 条主集，Recall@5 98.8%，引用准确率 100%。旧版这里的 4.4s / 9.8s / 7628 / 151 条是 11 月历史快照，不再作为当前值。

---

## 4. 业界实践对比

| 维度 | 本项目 | 业界常见做法 |
|---|---|---|
| 循环 | 手写 while + 状态机 | LangGraph 图 / OpenAI Agents SDK Runner |
| 思考 | 模型 content 即 Thought | ReAct 文本解析 / 原生 reasoning |
| 工具 | 反射生成 Schema + 统一 ToolResult | 装饰器注册 / MCP / 插件 |
| 上下文 | 四级裁剪（丢低价值、保结构） | 滑动窗口 + 摘要压缩 + 外部记忆 |
| 预算 | 真实 usage + 轮数 + 指纹 | 成本预算、超时、限流 |
| 断连 | finally + shield + 中断标记 | 持久化 checkpoint / 任务队列 |
| 可观测 | JSONL trace + artifact + 回放 | OpenTelemetry / LangSmith / Phoenix |
| 多轮恢复 | 记忆 10 轮 + 滑窗 | 检查点/恢复、会话存储 |

**和 ReAct 原论文的差异**：原论文靠文本协议驱动循环；
这里用原生 function calling 做 Action，Thought 不强制结构化。
相同点是"思考-行动-观察"的交替，以及每轮都基于 observation 重新决策。

**和 LangGraph 的差异**：LangGraph 把状态机显式化，好处是可暂停/恢复、
可视化、多 Agent；代价是抽象重。当前场景是单 Agent 线性循环，
手写更直接，也更容易逐行讲清楚。

**与生产的差距（主动说）**：

1. 没有摘要压缩，超长对话只能丢旧轮次；
2. 没有 checkpoint，进程重启后只能靠记忆文件恢复最近 10 轮；
3. 重复检测只看"连续相同"，A→B→A→B 不会触发；
4. token 是估算，不是精确 tokenizer；
5. 没有 per-tool 重试（失败直接回喂模型，由模型决定要不要重试）。

---

## 5. 已知边界与下一步

| 边界 | 影响 | 下一步 |
|---|---|---|
| 无摘要压缩 | 超长对话只能丢旧轮次 | 接 LLM 摘要 + 保留实体/数字 |
| 无 checkpoint | 进程重启只能靠记忆 10 轮 | 每步落盘，支持恢复 |
| 重复检测只看连续 | A→B→A→B 不触发 | 滑动窗口内的动作频次统计 |
| token 估算 | 预算有误差 | 用真实 usage 校准系数（评估阶段已做） |
| 无 per-tool 重试 | 网络抖动直接回喂模型 | 对幂等工具做一次指数退避 |
