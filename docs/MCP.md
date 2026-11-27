# MCP Server + Client：原理、追问链与业界对比

> 对应代码：
> - 协议层：`harness/mcp.py`（零 SDK 依赖）
> - SDK 适配：`app/infra/mcp_client.py`
> - 装配：`app/mcp/bind.py`
> - Server：`app/mcp/server.py`、`app/mcp/export.py`
> - 演示 server：`scripts/mock_hr_mcp.py`
>
> 复现：
> ```bash
> pip install -r requirements-mcp.txt
> python scripts/mcp_smoke.py          # Server：列工具 + 调检索
> python scripts/e2e_mcp_hr.py         # Client：真实子进程 + trace
> python scripts/e2e_mcp_hr.py --llm real
> ```
> 实测日期：2026-11-19（mcp 1.30.0，protocol 2025-11-25）

---

## 0. 一句话结论

项目本来就是一套 `ToolRegistry`：函数签名反射生成 JSON Schema，
调用失败统一收敛成 `ToolResult`。MCP 改造**没有重写任何一个工具**，
只做了两件事：

1. **Server**：把 `ToolSpec` 翻译成 `tools/list` / `tools/call`（stdio）；
2. **Client**：把外部 server 的工具翻译成 `ToolSpec` 注册进同一张表。

一句话：**一套定义，两种暴露；一个内核，两种工具来源。**

---

## 1. 我做了什么（两条链路）

### 1.1 Server：把知识库暴露给 Cursor / Claude Desktop

    Cursor / Claude Desktop
        │  stdio（JSON-RPC 2.0）
        ▼
    python -m app.mcp.server
        │  registry.specs() / registry.call()
        ▼
    ToolRegistry（6 个工具）→ Retriever / Qdrant / TicketStore

不复制实现：`list_tools` 遍历 `registry.specs()`，
`call_tool` 直接转调 `registry.call()`。改一次 docstring，两条链路同时生效。

### 1.2 Client：把 HR 系统挂进 ReAct 循环

    AgentLoop
        │  tool_call: mcp__hr__get_leave_balance
        ▼
    ToolRegistry（source="mcp:hr"）
        │  partial(source.call, "hr.get_leave_balance")
        ▼
    StdioMCPToolSource
        │  stdio（JSON-RPC 2.0）
        ▼
    python scripts/mock_hr_mcp.py   ← 真实子进程

模型看到的是合法函数名 `mcp__hr__get_leave_balance`，
发出去的是远端原名 `hr.get_leave_balance`。

---

## 2. 原理（每条都要能说出"不这么做会怎样"）

### 2.1 MCP 是什么

- 传输：JSON-RPC 2.0，消息按行分隔；stdio 或 Streamable HTTP；
- 握手：`initialize` 协商 `protocolVersion` 和 `capabilities`；
- 三类原语：
  - **tools**：模型决定调用（本项目只用了这一类）；
  - **resources**：应用决定读取（如 `kb://doc/…`）；
  - **prompts**：用户选择的模板；
- 工具定义就是 `name / description / inputSchema(JSON Schema)`。

和 function calling 的关系：**不同层**。
function calling 是"模型怎么表达要调工具"，
MCP 是"工具怎么被提供、被发现、被调用"。二者可叠加：
host 把 `tools/list` 转成 function schema 喂模型，模型出 `tool_calls`
后再回落到 MCP 的 `call_tool`。

### 2.2 为什么 stdio 必须把日志重定向到 stderr

stdio 传输下，**stdout 就是协议通道**：

    {"jsonrpc":"2.0","id":1,"result":{...}}\n
    {"jsonrpc":"2.0","method":"tools/call",...}\n

任何一行 `print("...")` 都会插进帧中间，客户端解析失败。
更糟的是客户端通常只报 `connection closed` / `Invalid JSON`，
看不出是哪个 `print` 干的。

这个项目里到处是 `print("[WARN] ...")`（Qdrant 降级、embedding 加载、限流降级），
所以不能只改某一个函数，必须**全局**把 stdout 指向 stderr：

    protocol_stdout = sys.stdout     # ① 先抓住真正的协议通道
    sys.stdout = sys.stderr          # ② 之后所有 print 都走 stderr

MCP 规范里 stdio server 的 stderr 就是"自由日志通道"，
客户端会把它转发到自己的日志面板。

### 2.3 为什么"先抓再重定向"的顺序不能反

`stdio_server()` 默认用 `sys.stdout.buffer` 作为输出流：

    if not stdout:
        stdout = anyio.wrap_file(TextIOWrapper(sys.stdout.buffer, encoding="utf-8"))

如果先 `sys.stdout = sys.stderr`，它拿到的就是 **stderr 的 buffer**，
JSON-RPC 会写进日志通道，客户端永远收不到响应。

所以必须：

    protocol_stdout = sys.stdout                    # 先抓
    sys.stdout = sys.stderr                         # 再重定向
    stdout = wrap(protocol_stdout.buffer, utf-8)    # 显式传回去

### 2.4 为什么编码要显式 UTF-8

Windows 默认 `gbk`。工具返回的中文（`年假`、`张伟`）一旦按 gbk 编码，
客户端按 UTF-8 解析就是乱码，JSON 解析还可能直接失败。
所以 stdin/stdout 都显式 `TextIOWrapper(..., encoding="utf-8")`。

日志编码则相反：要跟**终端对 stderr 的解码**一致（本机是 gbk），
否则日志会显示成 `姝ｅ湪鍔犺浇` 这种乱码。
这两个编码是分开的，别混。

### 2.5 为什么工具名不能带点号（这是会 400 的）

MCP 对工具名没有字符集限制，社区最常见的是 `server.tool`
（比如 `hr.get_leave_balance`）。

但 OpenAI 兼容接口的 function name 必须匹配：

    ^[a-zA-Z0-9_-]{1,64}$

而且**一个非法名字会让整批 `tools` 参数被拒绝** ——
不是那个工具失败，是这一轮请求直接 400，连本地工具一起用不了。

规范化分四步（`harness/mcp.py::exposed_tool_name`）：

1. 去掉与 alias 重复的前缀：`hr.get_leave_balance` + alias=hr → `get_leave_balance`；
2. 非法字符替换成 `_`；
3. 加前缀：`mcp__{alias}__{name}`；
4. 超过 64 字符时截断 + 8 位哈希后缀（防撞名）。

同时保留可逆映射：模型看到暴露名，发出去的是远端原名。
映射不用全局字典，而是用 `functools.partial` 钉在 `ToolSpec.func` 的闭包里 ——
不会出现"注册表改了、映射没改"的不同步。

### 2.6 一套定义，两种暴露

`ToolRegistry` 有两个出口：

    schemas()  → OpenAI function calling：{"type":"function","function":{...}}
    specs()    → 原始 ToolSpec：name / description / parameters

MCP 需要的是后者，不需要 OpenAI 外面那层包装。
所以不能复用 `schemas()`，也不该把"给模型看"和"对外暴露"混成一个方法。

### 2.7 远程工具为什么不做本地 pydantic 校验

本地工具的 `validator` 是从函数签名动态生成的 pydantic 模型；
远程工具的 schema 在 MCP server 那边，本地没有函数签名可反射。

硬造一个本地模型只会和远端 schema **漂移**，
而且 MCP server 的 SDK 已经按 `inputSchema` 校验（`validate_input=True`）。
所以远程注册时 `validator=None`，本地只保证参数是 dict。

代价要主动说：本地少了一层快速失败，参数错会多一次网络往返。

### 2.8 `isError` vs 协议错误

MCP 规范把错误分成两类：

- **协议错误**：JSON-RPC error（方法不存在、参数不是对象……）；
- **工具执行错误**：`CallToolResult(isError=true, content=[可读文本])`。

我们把 `ToolResult(ok=False)` 映射成后者：

    模型看到：为什么失败（可读文本）
    host 看到：isError=true（可以重试/降级/告警）
    连接状态：不受影响（⑤ 之后还能继续 list_tools）

这和内核"错误不是异常，是 observation"是同一条纪律。

### 2.9 生命周期：谁起进程，谁关进程

`stdio_client` / `ClientSession` 都是 async context manager，
一进一出对应"起子进程 / 杀子进程"。所以生命周期放在
FastAPI lifespan 的 `AsyncExitStack` 里，后进先出关闭。

`StdioMCPToolSource.aclose()` 是空实现：
连接由 context manager 负责，自己再关会出现"session 关两次、
子进程已死又 kill"的竞态。

Windows 下 SDK 用 Job Object 管理子进程，父进程退出时子进程会被一起回收。

### 2.10 上下文膨胀与白名单

每个工具的 schema 都会进 prompt。挂一个工具很多的 server
（GitHub MCP 有几十个工具），光定义就能吃掉几千 token。

所以配置支持 `allowlist`，**匹配远端原名**（写配置的人看的是 server 文档）。
本项目演示时只挂 1 个 HR 工具；本地 6 个工具 + 1 个远程 = 7 个。

### 2.11 为什么 HR 余额不进向量库

- **时效**：余额每天都在变，重新 embedding 不现实；
- **权限**：个人余额属于受限数据，不该被检索给所有人；
- **正确性**：向量检索是"相似"，不是"精确查询"。

MCP 的正确用法是：**制度类静态知识进知识库，个人实时数据走工具调用**。
这也是 Agent 和"纯 RAG 问答"的分界线。

---

## 3. 实现地图

| 文件 | 层 | 职责 |
|---|---|---|
| `harness/mcp.py` | L0 内核 | `RemoteToolDef`、`MCPToolSource` 协议、命名规范化（零 SDK） |
| `harness/tools.py` | L0 内核 | `register_remote()`、`source` / `result_kind`、ToolResult 透传 |
| `harness/loop.py` | L0 内核 | 用 `result_kind` 取代硬编码工具名；trace 记 `tool_source` |
| `app/infra/mcp_client.py` | L4 适配 | `StdioMCPToolSource`、`stdio_tool_source()` 生命周期 |
| `app/mcp/bind.py` | 装配 | 白名单、撞名跳过、批量注册 |
| `app/mcp/server.py` | 出站 | `tools/list` / `tools/call` / stdout 重定向 |
| `app/mcp/export.py` | 出站 | `ToolSpec → types.Tool`、`ToolResult → CallToolResult` |
| `app/main.py` | 装配 | lifespan 里连 server、注册、退出回收；SDK 局部 import |

---

## 4. 实测数字（可以直接背）

### 4.1 Server（`python scripts/mcp_smoke.py`）

```
server        : kb-agent v0.1.0
protocol      : 2025-11-25
capabilities  : ['experimental', 'tools']
共 6 个工具：search_knowledge / read_document_page / list_documents /
             create_ticket / check_ticket_status / current_time
tools/call search_knowledge → isError=False，命中 3 条
  - 考勤与休假管理办法.pdf p3 score=0.6158
  - 员工手册.pdf p4 score=0.5675
unknown tool → isError=True，之后仍能 list_tools（连接未损坏）
MCP SMOKE: PASS（6 项检查全部通过）
```

### 4.2 Client（`python scripts/e2e_mcp_hr.py`）

确定性脚本（FakeLLM）：

```
远端原名   : hr.get_leave_balance
本地暴露名 : mcp__hr__get_leave_balance
registry   : 7 个工具（6 本地 + 1 MCP）
answer     : 你（张伟）2026 年度年假共 10 天，已用 3 天，还剩 7 天
trace step 2: tool=mcp__hr__get_leave_balance ok=True 1ms tool_source=mcp:hr
```

真模型（`--llm real`，DeepSeek）：

```
steps=2  tokens=4044  stop_reason=answered
answer: 你的年假还剩 7 天（2026 年度共 10 天，已用 3 天）
        其中 2 天需在 2026-12-31 前使用 [hr 实时数据]
trace:  tool=mcp__hr__get_leave_balance  args={}  latency=2ms  tool_source=mcp:hr
```

注意 `args={}`：真模型没传工号，mock server 按 schema 默认值落到 E1001。

### 4.3 测试

- MCP 专项：15 个用例（命名、远程注册、白名单、撞名、`result_kind`）；
- 全量：231 passed / 5 skipped（共 236 个用例）。

---

## 5. 面试追问链与标准答法

### Q1：MCP 和 function calling 是什么关系？
不同层。function calling 是模型输出"要调工具"的格式；
MCP 是工具怎么被发现、被调用、被复用的协议。
两者叠加：host 把 `tools/list` 转成 function schema，模型出 `tool_calls` 后回落到 `call_tool`。

### Q2：为什么选 stdio，不选 HTTP？
本项目是本地单用户：stdio 零端口暴露、进程生命周期由宿主管理、不用鉴权。
远程多租户要 Streamable HTTP（旧的 HTTP+SSE 已废弃），
还要处理鉴权（OAuth 2.1）、会话隔离、并发。

### Q3：工具名为什么不能带点号？
OpenAI 的函数名只允许 `[A-Za-z0-9_-]{1,64}`。
一个非法名字会让**整批 tools 参数** 400，整轮对话都发不出去。
所以注册时就必须规范化，宁可启动时报错，也不要请求时被网关拒绝。

### Q4：为什么远程工具不做本地参数校验？
schema 在远端，本地没有函数签名；硬造一个 pydantic 模型只会和远端漂移。
MCP server 的 SDK 会按 `inputSchema` 校验，本地只保证参数是 dict。

### Q5：一个工具报错，为什么连接不断？
工具执行错误走 `CallToolResult(isError=true)`，不是 JSON-RPC error。
模型看到错误文本可以换参数/换工具，host 看到 isError 可以告警。
协议通道本身不受影响 —— 实测错误之后再 `list_tools` 仍然正常。

### Q6：server 挂了/超时怎么办？
三层：内核 `asyncio.wait_for(spec.timeout)`；MCP 层 `read_timeout_seconds`；
启动时 `initialize` 也有超时。
超时/断连都收敛成 `ToolResult(ok=False)`，模型可以改走本地工具或转工单。

### Q7：工具太多，上下文爆了怎么办？
allowlist 只挂当前场景需要的工具；描述前缀 `[alias]` 帮模型区分来源。
业界还在做工具分组、按需发现（`list_changed` 通知），
但主流模型仍是每轮全量 tools，所以客户端必须自己控。

### Q8：多个 server 工具撞名怎么办？
暴露名带 alias 前缀（`mcp__hr__x` / `mcp__crm__x`），
注册时检测冲突：撞了就跳过并告警，不静默覆盖 ——
否则"模型调的是谁"不可预期。

### Q9：为什么 HR 余额不放进知识库？
时效（每天变）、权限（个人受限数据）、正确性（相似检索 ≠ 精确查询）。
制度静态知识进向量库，个人实时数据走 MCP 工具，这是分界线。

### Q10：工具输出可信吗？
不可信。MCP server 返回的内容等同外部输入，是间接提示注入的入口。
项目里已有 `docs/INDIRECT_INJECTION.md` 的防御，MCP 输出必须走同一套清洗与引用校验，
不能因为"是我自己写的 server"就放行。

### Q11：生命周期谁管？Windows 下子进程会残留吗？
`AsyncExitStack` 管 session，SDK 用 Job Object 管子进程；
父进程退出时一起回收。
`aclose()` 故意空实现，避免"谁先关"的竞态。

### Q12：没有 Claude Desktop / Cursor，怎么测？
`scripts/mcp_smoke.py` 用 SDK 自带 client 起真子进程走完整 JSON-RPC，
不需要装任何 GUI。这也是最接近真实 host 的测法。

### Q13：生产还缺什么？
远程传输与 OAuth、多租户隔离、断线重连、指标与审计、
工具 schema 版本兼容性测试、server 白名单与签名校验。

---

## 6. 与业界生产实践的对比

| 维度 | 本项目 | 业界做法 |
|---|---|---|
| 传输 | stdio | stdio + Streamable HTTP（远程） |
| 鉴权 | 本地可信进程 | OAuth 2.1 / mTLS / API key |
| 工具发现 | `tools/list` 全量 + allowlist | 允许动态发现、分组、按需加载 |
| 错误语义 | `isError` + 可读文本 | 同 spec；协议错误走 JSON-RPC error |
| 生命周期 | AsyncExitStack + Job Object | 进程管理器 / 容器 / sidecar |
| 可观测 | trace 里的 `tool_source` | OpenTelemetry、审计日志 |
| 版本 | `mcp>=1.16,<2` | 语义化版本 + 兼容性测试 |

**和相邻方案的区别：**

- **OpenAI Plugins**：私有 manifest + HTTP，生态已边缘化；
- **LangChain Tool**：进程内 Python 可调用对象，没有跨进程协议，
  换语言/换 host 就要重写；
- **MCP**：跨进程、跨厂商、host 可复用同一个 server（Cursor 能调的东西，
  Claude Desktop 也能调）。

**我们与生产的差距（主动说）：**

1. 只支持 stdio，没有 Streamable HTTP 和 OAuth；
2. 单租户，没有按用户隔离的工具权限；
3. 没有断线重连，server 挂了要重启应用；
4. 没有工具调用指标（次数/失败率/p99），只有 trace；
5. 没有 schema 版本管理，server 升级可能悄悄改参数。

**为什么仍然值得做**：它把"工具"从一段 Python 代码升级成了
**可被外部复用的协议能力**，而且内核没有被 SDK 污染 ——
15 个单测全部离线可跑。

---

## 7. 简历 bullet（可直接粘贴）

> 接入 MCP：同一套 `ToolRegistry` 双形态暴露（function calling / MCP stdio），
> 6 个工具可被 Cursor 直接调用；Client 侧挂载 HR 系统 `hr.get_leave_balance`，
> 处理点号命名（→ `mcp__hr__get_leave_balance`）与白名单，
> 真模型两轮查到「剩余 7 天」并落 trace（`tool_source=mcp:hr`）。

一句话版（口头）：

> 我没重写工具，只是把同一套工具定义翻译成 MCP 协议；
> 服务端 6 个工具能被 Cursor 直接调，客户端能把 HR 系统挂进 ReAct 循环，
> 真模型两轮查出年假余额，trace 里能看到是哪个 server 提供的。

---

## 8. 下一步（如果继续演进）

1. Streamable HTTP 传输 + `X-Access-Token`，把 MCP 挂到现有 FastAPI 上；
2. 断线重连与健康检查（`/health` 报每个 server 的工具数）；
3. 工具调用的指标与审计（次数、失败率、p99、来源）；
4. 多 server 并发连接（`asyncio.gather` + 独立的 exit stack）；
5. 远程 server 的 OAuth / mTLS 与白名单签名。
