# 内核设计说明

> 本文记录 harness 四块核心设计：工具 Schema 自动生成、四级上下文裁剪、三重熔断、断连收口。
> 每块包含「关键代码 + 为什么这么做 + 不这么做会怎样」。
>
> 块四单独成节，因为它有一条完整的排查链：错误假设 → 实测打脸 → 定位根因 → 修复 → 再验证。

---

## 四个模块速览

| # | 块 | 一句话 |
|---|---|---|
| 1 | 工具 Schema 自动生成 | 签名反射 + pydantic 转 schema，但必须**内联 `$ref`**、**剥掉 `title`** |
| 2 | 四级上下文裁剪 | 按「信息损失」排序：先丢可再生的检索结果，后丢历史对话；兜底只掏空内容不删消息 |
| 3 | 三重熔断 | 三种「停」分开记；动作指纹**要排序参数键**，否则静默失效 |
| 4 | 断连收口 | 抛的是 `CancelledError` 不是 `GeneratorExit`；`finally` 里的 `await` 要 `shield` |

**一句话把四块串起来**：

> 内核要解决三件事：模型怎么知道有哪些工具（1）、上下文怎么不爆（2）、怎么保证停得下来（3）；
> 上线后补了第四件：用户中途关页面时怎么不丢现场（4）。

---

## 块 1：工具 Schema 自动生成

### 关键代码

```python
sig = inspect.signature(fn)
hints = typing.get_type_hints(fn)                    # 解析字符串注解
validator = create_model(f"{name}_Args", **fields)   # 交给 pydantic
raw = validator.model_json_schema()
raw = _inline_refs(raw)                              # 展开 $ref
raw = _strip_titles(raw)                             # 剥掉 title
```

### 三个非显然取舍

| 取舍 | 为什么 |
|---|---|
| **先建 pydantic 模型，再转 schema** | `Optional` / `Literal` / `Enum` / 默认值→required 的边界分支太多，pydantic 已经处理完了，自己遍历 `get_origin/get_args` 容易漏 |
| **必须内联 `$ref`** | `Literal` 会生成 `$defs` + `$ref`；**部分网关不支持 `$ref` 会静默忽略**——不报错，但参数定义消失，模型开始瞎填 |
| **剥掉 `title`** | pydantic 自动加 `"title": "Top K"`，对模型零信息量，但每轮请求都带；6 工具 × 3 参数 ≈ 几百 token/轮 |

## 块 2：四级上下文裁剪

### 四级顺序（**不是按编号，是按信息损失**）

| 级 | 操作 | 损失 | 排序依据 |
|---|---|---|---|
| 1 | 截断超长工具结果，尾部打 `[truncated]` | **无损** | 只变短，模型知道被截了，可改用精读工具 |
| 2 | 检索结果降级 top5→top3→top1 | **低损** | **检索是唯一可再生的**——丢了可以换 query 重查 |
| 3 | 历史对话滑窗（留最近 3 轮） | **中损** | 丢了就没了，影响指代消解（"那病假呢"） |
| 4 | 兜底：最早几条 observation 换占位符 | **高损** | 最后手段 |

**一句话原则：先丢可再生的，后丢不可再生的。**

### 三个非显然取舍

| 取舍 | 为什么 |
|---|---|
| **不装 tiktoken，按字符估** | 用 DeepSeek，tokenizer 不公开；cl100k 只是近似，中文误差可能 20%。"不准但可校准"好过"精确但用错 tokenizer" |
| **滑窗必须以「轮」为单位** | 按消息条数切会把 `assistant(tool_calls)` 和它的 `tool` 结果切到两个窗口，配对断裂 → 下次请求 400 |
| **兜底只替换 content，不删消息** | 同上：OpenAI 协议要求每个 `tool_call` 都有配对的 tool 消息 |

### 一个血泪 bug：`used_tokens` 混淆

```python
# 错误写法（已删）
used_tokens = max(used_tokens, fit.estimated_tokens)
```

`fit.estimated_tokens` 是**本次请求的上下文大小**，`used_tokens` 是**整个 run 的累计消耗**。

混用后果：`token_budget=50` 时 **steps=0**——光 system prompt 就 400 token，
"上下文 400 > 预算 50" 立刻熔断，**模型一次都没被调用**。

修复：删掉那行。上下文超预算由 ContextManager 裁剪，不该由熔断兜。

## 块 3：三重熔断

### 三种「停」必须分开记

| StopReason | 说明什么 | 该改什么 |
|---|---|---|
| `max_steps` | 任务太复杂，或 prompt 让它过度检索 | 调 prompt / 提高上限 |
| `budget_exhausted` | 上下文膨胀太快 | 改裁剪策略 |
| `loop_detected` | 模型陷在错误推理里 | 加约束 / 换模型 |

混成一个 `STOPPED` 的话，评估时只知道"10% 请求被熔断"，**不知道改哪里**。

### 三个非显然取舍

| 取舍 | 为什么 |
|---|---|
| **动作指纹要 `sort_keys=True`** | JSON 键顺序不固定，`{"a":1,"b":2}` 和 `{"b":2,"a":1}` 序列化后不同 → 同一调用被当两个动作 → **重复检测永不触发，且不报错** |
| **第二次就熔断，不给重试** | 工具是确定性的，同样输入必然同样输出。重复调用只可能因为模型没读到上次 observation、或陷在错误循环 |
| **熔断不抛异常** | 返回 `GuardDecision(allowed=False)`，调用方走降级（转工单）而不是 500。和 `ToolResult(ok=False)` 同一哲学 |

### 一个误归因的坑：`CANCELLED` 曾经不存在

最早没有 `CANCELLED` 这个 StopReason，断连时 trace 里记的是 **`max_steps`**（因为那是初始值）。

后果：排查"为什么这次请求停了"时，会去查"是不是 max_steps 设小了"，而真实原因是用户关了页面。
**误归因比没有信息更糟。**

## 块 4：断连收口

### 这块的特殊性：一条完整的排查链

它是唯一一块有**完整的「错误假设 → 实测打脸 → 定位根因 → 修复 → 再验证」链条**的。
而且涉及 `CancelledError` 和 `asyncio.shield`——多数人不知道的细节。

下面按时间线写，每一步都带证据。

---

### 第 0 步：问题是什么

流式模式下收口（`tracer.finish` + 写会话记忆）原本在循环**之后**：

```python
async for event in ...:
    ...
tracer.finish(...)      # ← 循环后面
self._remember(...)
```

用户关页面 → generator 被关闭 → 从 `yield` 处抛出 → **跳过循环之后的所有代码**。

后果：**trace 残缺 + 这轮对话不进历史**。

修法思路：把收口放进 `finally`。

---

### 第 1 步：错误假设 —— 「断连抛 `GeneratorExit`」

我的推理是：generator 被关闭时抛 `GeneratorExit`，所以：

```python
except GeneratorExit:
    cancelled = True
    raise
finally:
    tracer.finish(...)
    await self._remember(...)
```

**跑测试，直接失败**：

```
trace 行数 948 → 949     ← finally 确实执行了
stop_reason = max_steps  ← 初始值！
会话记忆 0 条
```

---

### 第 2 步：从「初始值」反推 —— 根本没进 except

**关键推理**：`max_steps` 是 `stop_reason` 的**初始值**。它没被改过，说明循环**从来没走到任何一个 `break` 分支**。

也就是说：循环是被异常打断的，但**那个异常没被我的 `except` 捕获**。

那唯一可能：**抛的不是 `GeneratorExit`**。

---

### 第 3 步：根因一 —— 真实断连抛的是 `CancelledError`

| 场景 | 抛什么 |
|---|---|
| 主动 `agen.aclose()` | `GeneratorExit` |
| **Starlette 取消 task（HTTP 断连走这条）** | **`asyncio.CancelledError`** |

**两者是完全不同的类型**，只捕前者会漏掉**所有真实断连**。

`GeneratorExit` 只有在你主动关 generator 时出现——**真实用户在浏览器点停止，永远不会触发它**。

**修复一**：

```python
except (GeneratorExit, asyncio.CancelledError):
    cancelled = True
    raise          # 两者都必须重新抛
```

**为什么必须重新抛**：

- 吞掉 `CancelledError` → asyncio 认为任务"拒绝被取消"，**从此再也取消不掉**，事件循环一直等它
- 吞掉 `GeneratorExit` → generator 无法正确关闭，`aclose()` 会挂起

---

### 第 4 步：再测 —— 还是没写进记忆

`stop_reason` 现在对了（`cancelled`），但**会话记忆还是 0 条**。

---

### 第 5 步：根因二 —— cancel 之后，`finally` 里的 `await` 立即失败

**这是最反直觉的一条**：即使你捕到了 `CancelledError`、进了 `finally`，
里面**任何 `await` 都会立即再抛一次 `CancelledError`**——因为 task 已经被标记为取消状态。

所以 `await self._remember(...)` 根本走不到真正的 `to_thread` 调用。

**修复二**：

```python
try:
    await asyncio.shield(self._remember(session_id, question, content))
except asyncio.CancelledError:
    # shield 在外层被取消时立即抛 CancelledError，但内部协程仍在后台跑。
    # 这里吃掉它，让 finally 能继续往下走（构造 result）。
    pass
except Exception:
    # aclose() 时事件循环可能正在关闭，await 会抛 RuntimeError。
    pass
```

**`asyncio.shield` 的作用**：把内部协程"隔离"出来，外层被取消时它仍在后台跑完。
代价是**这里不再等它完成**（等不了），只是保证它不会被取消掉。

---

### 第 6 步：再测 —— 记忆有了，但内容是空的

记忆 2 条，`stop_reason=cancelled`，但 `assistant` 内容是**空串**。

而我的降级文案写的是"**已保留已生成的部分**"——**这句话是假的**。

---

### 第 7 步：根因三 —— `answer` 只在循环结束时赋值

断连时循环没跑完，`answer` 还是空串。

**修复三**：在**循环外**累积已生成的文本：

```python
partial_text = ""                      # 循环外
...
    if delta.content:
        text_parts.append(delta.content)
        partial_text += delta.content  # 循环内累积
        yield AgentEvent("token", ...)
...
finally:
    if cancelled and partial_text:
        answer = partial_text          # 用累积的，不是 answer
```

**再测，记忆里存的是**：

```
assistant: 我先
```

**这 2 个字就是证据**：模型刚生成了 2 个字就被打断了，而记忆里确实留下了这 2 个字。
"保留已生成部分"这句话**从文案变成了事实**。

---

### 第 8 步：最后一个问题 —— 半截答案会带偏下一轮

记忆里存着 `assistant: "我先"`，下一轮模型看到会以为**上一轮还没说完**，可能接着往下写。

**修复四**：打标记

```python
CANCELLED_MEMORY_NOTE = "\n\n[本轮回答因连接中断而未完成，以上内容不完整]"
```

实测验证：断连后第二轮问住宿标准，模型**答的是住宿**，开头 60 字内没有"继续/接着/刚才"。

**为什么不断言"太短就不存"**：

- 不存 user → 用户下句说"刚才那个"，模型一片空白，体验更差
- 只存 user 不存 assistant → 部分模型的 messages 校验对连续 user 会告警

---

### 最终代码骨架

```python
cancelled = False
partial_text = ""
try:
    while step < max_steps:
        ...
        yield AgentEvent("token", ...)
except (GeneratorExit, asyncio.CancelledError):
    cancelled = True
    raise
finally:
    if cancelled:
        stop_reason = StopReason.CANCELLED
        if partial_text:
            answer = partial_text
    if not answer:
        answer = _DEGRADE_TEXT.get(stop_reason, "处理未完成。")

    tracer.finish(stop_reason=stop_reason.value, answer=answer, ...)

    if stop_reason in (ANSWERED, TICKET_CREATED, CANCELLED):
        content = answer + (CANCELLED_MEMORY_NOTE if cancelled else "")
        await asyncio.shield(self._remember(session_id, question, content))
```

---

## 附：限流的三项实测

> 复现：`python scripts/verify_rate_limit.py`

### 实测数字（2026-11-13，额度 20/分钟）

| # | 测什么 | 结果 |
|---|---|---|
| ① | 同一 IP 第 21 次 | **429**；前 20 次全 200 |
| ② | 不同 IP 是否独立 | **是**：A 打满后 B 的第 1 次仍 200，B 第 21 次才 429 |
| ③ | `--workers 2` | 打 100 次：**1 worker 过 20，2 workers 过 40**（**精确 2 倍**） |

### v2：限流搬到 Redis（2026-11-19，额度 20/分钟）

复现（需要先 `docker compose up -d redis`）：

```bash
python scripts/verify_rate_limit.py --backend process   # 基线：额度放大
python scripts/verify_rate_limit.py --backend redis     # 修复：不放大
```

| 后端 | 1 worker | 2 workers | 结论 |
|---|---|---|---|
| `process` | 200×20 / 429×80 | 200×**40** / 429×60 | 放大 **2.0 倍**（缺陷） |
| `redis` | 200×20 / 429×80 | 200×**20** / 429×80 | 放大 **1.00 倍**（修复） |

三个实现要点（都在 `app/infra/rate_limit.py`）：

1. **必须用 Lua 包成一个原子操作**。`ZREMRANGEBYSCORE → ZCARD → ZADD → PEXPIRE`
   分四条命令发的话，A、B 两个 worker 会同时读到 `ZCARD=19`（没满），然后都放行。
2. **时间用 `redis.call('TIME')`，不是客户端时钟**。多台机器漂 2 秒，
   就足以让一台机器多放行一批请求，或者刚重置的窗口被“未来时间戳”打满。
3. **ZSET 成员带 uuid**。同一毫秒、同一个 IP 的两次请求如果成员相同，
   后一次会覆盖前一次，计数少 1 —— 并发够高就能绕过。

降级：Redis 超时/断开 → **回退进程内限流**，不是放行。限流保护的是按量计费的
LLM 接口，fail-open 等于把账单交出去。代价是降级瞬间本地计数从 0 开始，
最坏多放行 `limit` 次；`/health` 的 `detail` 会标 degraded。

### 429 响应的真实形状

```
status : 429
headers: content-length: 63
         content-type: application/json
body   : {"detail":"请求过于频繁：每 IP 每分钟最多 20 次"}
```

**没有 `Retry-After`**。这是个真实缺陷：客户端只知道“被限了”，不知道多久后能重试，
只能无脑退避。要补的话一行就够（`JSONResponse(..., headers={"Retry-After": "60"})`），
但补了必须同步改测试（`test_rate_limit_429_body_and_headers` 故意锁住了“现在没有”）。

### 两个非显然的细节

**① 白名单只免口令，不免限流**

`/health` 和 `/` 不需要口令，但**计入限额**。理由：否则 `/health` 就是一个免费的压测入口。

代价（要主动说）：前端每 15 秒轮询 `/health` 一次 → 每分钟吃掉 4 次额度。
额度 20 时，用户实际可用 16 次。这是**用体验换防刷**的取舍。

**② 探活不能用 HTTP**

写验证脚本时踩的：用 `/health` 做“服务就绪”探活，它会吃掉 1 次配额，
导致「1 worker 只过 19 次」的假失败。改成只探 TCP 端口（`socket.create_connection`）。
