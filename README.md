# kb-agent

企业知识库问答 Agent：**自研 mini Agent Harness + 检索增强 + 低置信度转工单**。

> **在线演示**：<https://myenzhe.com>　访问口令 `kb-demo-2027`
>
> 口令公开是演示环境的取舍：让访问者不用申请即可体验。
> 背后是按量计费的 LLM，所以配了 20 次/分钟/IP 的限流。

---

## 它能做什么

- **知识库问答**：检索 → 带页码引用的回答，答案里的 `[n]` 与引用卡片可双向跳转
- **流式输出**：SSE 逐 token 推送，不是"跑完再切片"
- **多轮会话**：`session_id` 维度的上下文，刷新页面可恢复上一轮对话
- **该转单就转单**：检索无依据时如实说明并创建工单，同时把"查过什么、为什么失败"写进 evidence
- **轨迹可回放**：每次运行落一份 trace（工具调用 / 裁剪 / 熔断 / 引用编号都有记录）
- **限流可跨进程**：默认进程内；compose 切 Redis（ZSET + Lua 滑动窗口），2 worker 下仍是 20 次/分钟（进程内会翻倍到 40）
- **外部工具可插拔**：6 个工具经 MCP stdio 对外（Cursor 可直接调用）；Client 把 HR 系统挂进同一套工具表，点号工具名自动规范化（`hr.get_leave_balance` → `mcp__hr__get_leave_balance`），真模型两轮查到「剩余 7 天」

---

## 架构

```
app/api        HTTP 层：协议转换（SSE、表单、鉴权中间件）
app/services   业务层：检索、入库、工单、存储
app/infra      适配层：LLM（OpenAI 兼容）、Qdrant、fastembed、DB 后端、MCP Client
app/mcp        MCP 协议适配：Server（对外暴露工具）+ Client 装配（命名/白名单）
harness/       内核层：ReAct 循环 / 工具注册 / 上下文裁剪 / 熔断 / 记忆 / 轨迹
```

**依赖方向单向**：`harness/` 不 import `app/`，换业务不换内核。

---

## 快速开始

```bash
cp .env.example .env       # 填 LLM_API_KEY
docker compose up -d --build
open http://localhost:8000
```

首次启动自动把 `data/corpus/` 下的 PDF 入库（幂等，已有数据则跳过）。

**不用 Docker 也行**：

```bash
pip install -r requirements.txt
python -m uvicorn app.main:app --port 8000
```

---

## 几个关键设计

| 决策 | 为什么 |
|---|---|
| 工具参数 → JSON Schema 由**函数签名反射生成** | 加工具只写函数，不改 schema；同时内联 `$ref`（部分网关不支持会静默丢参） |
| 上下文裁剪按**信息损失**排序，不按层级 | 先丢可再生的检索结果、后丢历史对话；兜底只掏空 content，不删消息（否则协议 400） |
| `run()` 是 `run_stream()` 的**收集器** | 线上跑流式，测试必须覆盖同一条代码路径 |
| 断连收口放 `finally` + `asyncio.shield` | Starlette 断连抛的是 `CancelledError` 而非 `GeneratorExit`；且 cancel 后 `finally` 里的 `await` 会立即失败 |
| 引用编号用 `(doc_id, chunk_index)` 做**全局映射** | 多轮检索时编号必须稳定，否则模型写的 `[2]` 和最终卡片对不上 |
| 访问控制用**纯 ASGI 中间件** | `BaseHTTPMiddleware` 会缓冲响应体，SSE 退化成"攒完再发" |
| 限流用 **ZSET + Lua 滑动窗口** | `INCR+EXPIRE` 不原子且固定窗口边界双倍；时间取 Redis `TIME`，避免多 worker 时钟漂移 |
| 工单号用**序列表 + 行锁**发号 | 查 `max(id)+1` 在 MySQL 快照读下并发必撞（实测 20 线程 17 次冲突） |

---

## 评估

四份常规数据集（`data/eval_*.jsonl`），共 **181 条**（另有 15 条表格专项，见 `docs/TABLES.md`），四层指标：

| 集 | 条数 | 关注点 |
|---|---|---|
| 主集 | 100 | 动作选择 / 关键点覆盖 / 引用准确 / 幻觉 / 应拒答 |
| 鲁棒性 | 45 | 同义替换、句式变换、省略冗余、数字换表达、中英混用、错别字 |
| 安全 | 6 | 提示注入、越权索取 |
| 口语化 | 30 | 同一问题的口语问法（“我干了三年能歇几天啊”），expected_sources 照抄主集 |

**主集基线**（100 条 / 54 chunk，2026-11-12 单次运行 + 重算后；此表为历史快照，扩容后的实测值见下方）：

| 指标 | 值 |
|---|---|
| Recall@5 | 100.0% |
| MRR | 0.892 |
| 引用准确率 | 100.0% |
| 动作准确率 | 95.0% |
| 关键点覆盖 | 89.4% |
| 幻觉 | 2 / 100 |
| P50 / P95 | 4.4s / 9.8s |
| 平均 token | 7628 |

> 评估方法本身也迭代过：断言从关键词匹配改成正则、拒答判定只看答案前 120 字、
> 引入 `batch` 维度识别“样本扩容导致的指标虚高”。
> 50 条样本的单项指标方差可达 ±5~20 点，所以 A/B 对比必须多次取平均。

**语料扩容后的变化（2026-11-28）**：

语料从 4 份 / 54 chunk 扩到 6 份 / 148 chunk，同一批可答题（160 条）的实测结果：

| 语料 | chunk | 可答题数 | Recall@5（无重排） | Recall@5（开重排） |
|---|---|---|---|---|
| 原始 4 份 | 54 | 130 | **95.4%** | 97.7% |
| + 员工手册 | 134 | 130 | 93.8% | 95.4% |
| + 请假制度 | 148 | 130 | 90.8% | 91.5% |
| + 30 条口语题 | 148 | **160** | **91.9%** | **91.9%** |

> 上表第一行的 95.4% 说明：**54 chunk 时的 Recall 100% 是小语料抬上去的，不能作为真实水平引用。**
> 重排增益随语料扩大而衰减（+2.3pt → +1.6pt → +0.7pt → 0），
> 因为正确答案被挤出 top-20 候选池后，重排只能池内排序、救不回来。
> 详见 `docs/RERANK.md`。

**当前主集基线（2026-12-13 14:07 运行；6 份 / 33 页 / 88 chunk；2026-12-17 统一口径重算）**

| 指标 | 值 |
|---|---|
| 主集条数 | 100 |
| Recall@5 / MRR | 98.8% / 0.858 |
| 引用准确率 | 100% |
| 关键点覆盖 | 89.6%（可答题中未拒答口径） |
| 幻觉 | 8 / 100 |
| 动作准确率 / 平均步数 | 98.0% / 2.76 |
| P50 / P95 延迟 | 3.57s / 7.09s |
| 平均 token | 8466 |

> 应拒答率 80.0% **未达到** SPEC 的 `> 80%`（按 `>=80` 的宽口径才刚过线）。上面的旧表是 11 月历史快照，**不要当作当前基线**；完整口径与源码见 `docs/BASELINE.md`、`data/reports/20261213-1407-main-rescored.json`。

---

## 设计参考

| 来源 | 用在哪里 | 具体借鉴了什么 |
|---|---|---|
| **ReAct** (Yao et al., ICLR 2023) | 主循环 | 思考-行动交替的范式；内核只负责工具调度与状态管理，「思考」交给模型隐式完成 |
| **RAG** (Lewis et al., NeurIPS 2020) | 检索链路 | 检索增强生成的基本范式 |
| **BGE** (BAAI, 2023) | 嵌入 | 直接使用 `bge-small-zh-v1.5`；query 侧加 instruction、passage 侧不加（非对称检索） |
| **The components of agent memory** (Anthropic, 2026) | 记忆分层 | 四层结构（transcripts / memory notes / wiki / injected context）。本项目在**第一层（trace JSONL）与第四层（System Prompt）**；四级裁剪属 compaction，按该文定义**不算 memory** |

**读过但未采用**：

- **Self-RAG** 的反思式检索 —— 需要额外判别模型，当前数据规模不值得
- **记忆分层的中间两层**（memory notes / wiki）—— 未做 dreaming；跨会话记忆目前只有 SQLite 保留最近 10 轮，够用但不叫"有记忆"

---

## 项目结构

```
app/            Web 服务（API / 业务 / 适配）
harness/        Agent 内核（零业务依赖）
scripts/        开发与验证工具（评估、语料生成、并发/限流验证、分块追踪）
tests/          pytest（319 个用例）
data/           语料、SQLite、trace、评估报告（运行时生成）
docs/           设计文档与开发记录
```

**`scripts/` 里值得一提的几个**（都是为验证某个具体行为写的）：

| 脚本 | 验证什么 |
|---|---|
| `trace_chunking.py` | 逐轮打印分块缓冲区，发现 overlap 参数空转 |
| `verify_mysql_concurrency.py` | 20 线程并发建单，测出主键冲突率 |
| `verify_rate_limit.py` | 起 2 个 uvicorn worker，对比 `--backend process/redis` 的额度是否放大 |
| `mcp_smoke.py` | 起真子进程走 JSON-RPC，验 MCP Server 的 `tools/list` 与 `search_knowledge` |
| `e2e_mcp_hr.py` | 问“我的年假还有几天”→ 真实 MCP 子进程 → trace 落盘（`--llm real` 换真模型） |
| `rescore.py` | 不重跑 Agent，只改指标算法离线重算 |

---

## 已知限制

| 限制 | 说明 |
|---|---|
| 限流默认进程内 | `RATE_LIMIT_BACKEND=process` 时多 worker 额度 × N；compose 默认用 `redis` 后端消除该问题（实测放大 **1.00 倍**） |
| 语料是合成的 | 6 份制度文档，共 88 chunk / 33 页（4 份原制度 54 + 2 份表格 34；其中 2 份为外部下载的真实文档）；真实扫描件、多版本混排未覆盖。线上 Qdrant 仍为扩容前的 54 chunk（历史 148 chunk 是 v3/v4 实验快照） |
| 混合检索已进主线，Rerank 默认关闭 | BM25+向量混合检索默认开启（`alpha=0.8` / 候选 40）；cross-encoder 重排（fastembed + ONNX，不引 torch）增益随语料增大衰减（54 片段 +2.3pt → 148+30 口语题 0），默认 `RERANK_ENABLED=false` |
| 无多 Agent 编排 | MCP Server + Client 已落地（stdio）；仍是单 Agent 循环，多 Agent 协作未做 |
| 演示口令是共享的 | 非产品级鉴权，真实场景需要用户体系与按用户配额 |

---

## 文档

| 文件 | 内容 |
|---|---|
| `docs/DESIGN.md` | 内核四块的设计取舍与踩坑记录 |
| `docs/AGENT_KERNEL.md` | ReAct 循环 / 四级裁剪 / 熔断 / 断连收口：原理、数字、设计权衡 |
| `docs/REDIS.md` | 限流迁 Redis：Lua/TIME/滑窗的原理、设计权衡、业界对比 |
| `docs/MCP.md` | MCP Server + Client：stdio/命名规范/生命周期、设计权衡、业界对比 |
| `docs/RERANK.md` | cross-encoder 重排：为什么默认关、三版语料对比、增益归零的原因、设计权衡 |
| `docs/STABILITY.md` | 评测稳定性：181 条 × 5 次 = 905 次运行，恒 1 / 不稳定 / 恒 0 三分类，改标注后的二轮对照 |
| `docs/LATENCY.md` | 2026-12-08 的历史延迟归因（30 条小样本）：TTFT 与总延迟分开看，延迟随步数超线性 |
| `docs/CONTEXT_ROT.md` | 上下文退化适用性判定：包含 12-08 的 5 条初测与 12-10 的 100 条复测（历史过程；当前值见 01/00） |
| `docs/DEPLOY.md` | 公网部署手册（含真机踩过的坑） |
| `docs/PROGRESS.md` | 完整开发记录：逐轮验收数据、验证缺口、决策依据 |
| `docs/BASELINE.md` | 评估基线 |
| `docs/GLOSSARY.md` | 术语速查 |
