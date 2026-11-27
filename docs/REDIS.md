# Redis 限流：原理、追问链与业界对比

> 对应代码：`app/infra/rate_limit.py`、`app/infra/redis_client.py`、`app/api/auth.py`
> 复现：
> ```bash
> docker compose up -d redis
> python scripts/verify_rate_limit.py --backend process   # 基线
> python scripts/verify_rate_limit.py --backend redis     # 修复后
> ```
> 实测日期：2026-11-19（Windows，额度 20/分钟，每次 100 个请求）

---

## 0. 一句话结论

限流本身很简单，难的是**多进程共享状态时的正确性**。
这个项目把限流从进程内 deque 迁到 Redis，用 **ZSET + Lua** 做滑动窗口，
并用**对照实验**证明：2 worker 下通过数从 40 回到 20。

面试时不要把它讲成"我用了 Redis"，要讲成
**"我发现了一个自己写进 README 的缺陷 → 量化它 → 修掉 → 复测"**。

---

## 1. 问题从哪来（不是"想加 Redis"）

v1 的限流是 `RateLimiter`：`deque` 存时间戳，进程内存。

代码注释和 README 里都写明了边界：

- 多 worker 时每个进程各算各的，实际额度 = 配置值 × worker 数
- 进程重启后清零

这不是猜测，而是 `scripts/verify_rate_limit.py` 起两个真实 uvicorn worker 打出来的：

| 后端 | 1 worker | 2 workers | 放大 |
|---|---|---|---|
| process（修复前） | 200×20 / 429×80 | 200×**40** / 429×60 | **2.00×** |
| redis（修复后） | 200×20 / 429×80 | 200×**20** / 429×80 | **1.00×** |

验收标准就一句话：**同一个脚本、同一台机器，把倍数从 2.00 压到 1.00。**

---

## 2. 原理（每一条都要能讲出"不这么做会怎样"）

### 2.1 为什么必须换存储

限流状态是**跨请求、跨进程**的：

    worker-1 收到第 1 次请求 → 本地计数 1
    worker-2 收到第 2 次请求 → 它的本地计数还是 0

进程内计数在单 worker 下是精确的，多 worker 下就是 N 份独立配额。
这不是"性能优化"，是**正确性缺陷**。

### 2.2 为什么是滑动窗口，不是固定窗口

固定窗口（每分钟一个计数器）有两个问题：

1. **边界双倍**：00:59 打满 20 次，01:00 又能打满 20 次 → 实际 2 秒 40 次；
2. **`INCR + EXPIRE` 不原子**：`INCR` 成功、`EXPIRE` 失败时，key 永不过期，
   用户会被**永久限流**（比不限流更难排查）。

滑动窗口用「时间戳集合」代替「计数」：

    ZREMRANGEBYSCORE 淘汰 now-window 之前的成员
    ZCARD >= limit  → 拒绝
    否则 ZADD 当前时间戳

代价是每个 key 存 `limit` 个成员（20 个，约 1KB），
对本项目这种量级完全可以忽略；换来的是没有边界突发。

### 2.3 为什么必须用 Lua（竞态的具体交错）

四条命令分开发，会出现这个交错：

    t0  A: ZCARD = 19      （还没满）
    t1  B: ZCARD = 19      （也没满）
    t2  A: ZADD  → 20
    t3  B: ZADD  → 21      ← 放行了第 21 次

Lua 在 Redis 里是**单线程原子执行**的，中间不会被其它命令插队。
也不能用 `MULTI/EXEC`：事务里拿不到 `ZCARD` 的返回值做分支；
`WATCH` 能实现乐观锁，但高并发下会不断重试。

### 2.4 为什么时间取 Redis TIME

多 worker 可能分布在多台机器上，客户端时钟会漂移。假设 A 快 2 秒：

    A 写入 score = now + 2000
    B 用 now - window 淘汰 → 淘汰不到 A 的"未来"记录
    → 窗口被未来时间戳占满，B 的请求全被拒

反过来 A 慢 2 秒，则窗口刚重置又会被算进旧窗口，多放行一批。
所以时间必须来自**同一个时钟源** —— `redis.call('TIME')`。

Redis 7 默认使用脚本效果复制（effect replication），
脚本内调用 `TIME` 是安全的；这也是为什么版本锁在 Redis 7。

### 2.5 为什么 ZSET 成员要带 uuid

`ZADD key score member`：member 相同会**覆盖**而不是新增。

    同一毫秒、同一个 IP 的两次并发请求
    → member 都是 "1750000000000"
    → 第二次覆盖第一次，计数少 1

并发够高时，攻击者可以靠这个把计数压下去。所以成员用
`毫秒时间戳:uuid4`，保证唯一。

### 2.6 为什么降级到进程内，而不是放行

Redis 超时/断开时，代码回退到 `ProcessRateLimiter`：

    放行（fail-open）= 把按量计费的 LLM 接口裸露出去，账单不可控
    回退（fail-closed 到弱限流）= 额度变成 N 倍，但仍有上限

代价要主动说：降级瞬间本地计数从 0 开始，最坏多放行 `limit` 次。
`/health` 的 `detail` 会标 `限流降级（Redis 不可用，已回退进程内）`，
不藏在日志里。

### 2.7 为什么客户端是懒连接、超时 0.5 秒

`create_app()` 是同步函数，中间件的构造**早于 lifespan**：

    app = create_app()          # 同步，不能 await
    app.add_middleware(...)     # 中间件实例在这里/启动时创建
    lifespan()                  # 之后才跑，才能 await ping

所以在 `create_app` 里只能构造 `RedisClient`（保存 url），
真正的 `from_url` 和 `ping` 延迟到第一次使用 / lifespan 探活。

超时 0.5 秒也是刻意的：限流在**每个请求的入口**，属于热路径。
socket_timeout 设 3 秒的话，Redis 卡住时每个请求都要先等 3 秒才降级 ——
这比限流失效更严重。

### 2.8 key 设计与内存

    kb:rl:{ip}          # 前缀:用途:维度
    PEXPIRE = window    # 每次放行重设

- 前缀让"清测试数据 / 区分环境"能按前缀批量处理（脚本里用 SCAN，不用 KEYS）；
- TTL 保证空闲 IP 自动消失，不会永久占内存；
- `maxmemory 128mb + allkeys-lru` 是兜底：内存满了淘汰最久未用的 key，
  而不是写入失败；
- 单 key 单 slot，天然兼容 Redis Cluster（不会 CROSSSLOT）。

### 2.9 我们没做的两件事（要主动说）

1. **EVALSHA**：`redis.eval()` 每次都把整段 Lua 发过去（约 700 B）。
   当前 QPS 下可以忽略；上量后应改 `register_script` / Redis Functions（7.0）。
2. **RAG 缓存**：算过账。P50 4.4s 里 LLM 占绝大部分，
   embedding + 检索只有几十毫秒，缓存命中最多省 1%，却要引入
   索引版本号和失效策略。**收益不匹配复杂度，所以主动不做。**

---

## 3. 实现地图

| 文件 | 职责 | 关键点 |
|---|---|---|
| `app/infra/redis_client.py` | 连接、探活、超时、key 前缀 | 懒连接；`startup()` 不抛异常 |
| `app/infra/rate_limit.py` | `RateLimiter` 协议 + 进程内 + Redis + 工厂 | Lua 脚本；降级；`stats()` |
| `app/api/auth.py` | ASGI 中间件 | 先限流后鉴权；`await limiter.allow(ip)` |
| `app/main.py` | 装配 | 中间件注入 limiter；lifespan 探活/关闭 |
| `app/core/config.py` | 配置 | `RATE_LIMIT_BACKEND` / `REDIS_*` |
| `docker-compose.yml` | Redis 服务 | 128MB + allkeys-lru + 不持久化 + 只绑 127.0.0.1 |

设计上和 `db_stores.py` 的 SQLite/MySQL 双实现同源：
**接口一致，实现各写一份**，不在一个类里到处 `if backend == ...`。

---

## 4. 实测数字（可以直接背）

命令：

```bash
python scripts/verify_rate_limit.py --backend process
python scripts/verify_rate_limit.py --backend redis
```

结果（额度 20/分钟，每次 100 个请求）：

| 后端 | 1 worker | 2 workers | 结论 |
|---|---|---|---|
| process | 200×20 / 429×80 | 200×**40** / 429×60 | 放大 2.00×（缺陷） |
| redis | 200×20 / 429×80 | 200×**20** / 429×80 | 放大 1.00×（修复） |

另外两项（两种后端都过）：

- 同一 IP：前 20 次 200，第 21 次 429；body 为
  `{"detail":"请求过于频繁：每 IP 每分钟最多 20 次"}`
- 不同 IP：A 打满后 B 第 1 次仍 200，B 第 21 次才 429

脚本每次运行会清理本次产生的 key（本次 5 个），
前缀 `kb_rlverify_<pid>_<ts>`，不会污染业务 key。

---

## 5. 面试追问链与标准答法

### Q1：为什么不用 `INCR + EXPIRE`？
两个问题。一是两条命令不原子，`EXPIRE` 丢了这个 key 就永不过期，
用户被**永久限流**；二是固定窗口有边界突发，59 秒和 61 秒能各打满一次。
所以用 Lua 包住整个"淘汰 + 判断 + 写入"。

### Q2：为什么用 ZSET，不用计数器？
滑动窗口要按时间淘汰，ZSET 的 score 就是时间戳，
`ZREMRANGEBYSCORE` 一条命令完成淘汰，`ZCARD` 判断，语义天然对应。
计数器的近似滑窗（双窗口加权）内存更省，但会多放行一批，
面试里要能说清"我们选精确，因为量级小"。

### Q3：Redis 挂了怎么办？
回退进程内限流，并在 `/health` 报 degraded。
**不是放行**：限流保护的是按量计费的 LLM key，fail-open 等于把账单交出去。
代价是降级瞬间本地计数从 0 开始，最坏多放行 limit 次。

### Q4：多 worker 时钟不一致怎么办？
时间取 `redis.call('TIME')`，不用客户端时间。
客户端时钟快 2 秒会把"未来"记录写进 ZSET，慢 2 秒会让窗口提前重置。

### Q5：为什么不用本地缓存/单机就够了？
单 worker 下本地确实更快，所以**默认仍然是 process**。
Redis 只在多 worker/多实例时需要。这也是为什么
`RATE_LIMIT_BACKEND` 默认 `process`，和 `DB_BACKEND` 默认 sqlite 同理：
测试和本地开发不能依赖必须起容器的服务。

### Q6：内存会不会爆？
每个 key 最多 `limit` 个成员，`PEXPIRE=window` 自动回收；
Redis 配了 `maxmemory 128mb + allkeys-lru` 兜底。
10k 个活跃 IP × 20 成员 ≈ 10MB 量级。

### Q7：QPS 上限在哪？
单 key 的 Lua 是 O(limit)（`ZREMRANGEBYSCORE` + `ZCARD`），
20~60 的额度下微秒级。真正的瓶颈是 Redis 单线程和网络 RTT；
再往上要分片（按 IP hash）或用本地+全局两级限流。

### Q8：为什么 429 没有 `Retry-After`？
这是已知缺陷，`tests/test_auth.py` 故意锁住了"现在没有"。
补一行 header 很容易，但会让前后端契约和面试话术同时变化，
所以先保持现状并写进文档 —— **不假装它不存在**。

### Q9：怎么证明真的生效？
对照实验：同一个脚本、同一台机器、同一个额度，
只改 `--backend`。process 是 40，redis 是 20。
再加上"停掉 Redis 后仍然 429"的降级验证。

### Q10：为什么 Redis 连接是懒建的？
`create_app` 是同步的，中间件构造早于 lifespan，不能在那里 await。
懒连接 + lifespan 探活，既避免 import 阶段绑错事件循环，
也让"Redis 没起来"不至于让进程起不来。

### Q11：Redis Cluster 下这段 Lua 能跑吗？
能。只操作一个 key（`kb:rl:{ip}`），天然在同一个 slot。
如果以后要同时操作"每 IP"和"全局"两个 key，需要 hash tag（`{rl}`）把它们放到同一 slot。

### Q12：为什么不做 RAG 缓存？
算过：P50 4.4s，缓存省的是几十毫秒，收益 1% 量级，
却要引入索引版本号、失效策略、命中率监控。
收益不匹配复杂度，主动不做 —— 这题考的是判断力，不是技术栈。

---

## 6. 与业界生产实践的对比

| 方案 | 代表 | 算法 | 状态存哪 | 适用 |
|---|---|---|---|---|
| nginx `limit_req` | nginx | 漏桶 | 单机内存 | 边缘入口，不跨节点 |
| `limit-count` | APISIX / Kong | 固定窗口 | Redis（可选 local） | 网关级配额 |
| Global Rate Limit | Envoy | 外部 gRPC 服务 | Redis / 专用服务 | 服务网格 |
| Token Bucket | Stripe（公开博客） | 令牌桶 | Redis | 平滑限速 + 允许突发 |
| 近似滑窗 | Cloudflare 边缘 | 多计数器加权 | 边缘节点 | 超高 QPS |
| `CL.THROTTLE` | Redis Cell 模块 | GCRA | Redis | 需要装模块 |
| 进程内 | Sentinel / Resilience4j | 滑动窗口/令牌桶 | JVM 内存 | 单实例自保 |

**我们和生产的差距（主动说）：**

1. 没有 `EVALSHA`/Functions，脚本每次全量传输；
2. 没有 Prometheus 指标（只暴露 `stats()` 和 `/health` 文本）；
3. 没有 `Retry-After`，客户端只能无脑退避；
4. 没有两级限流（本地预检 + 全局精确），高 QPS 下本地预检能挡掉大部分流量；
5. 没有按用户/租户配额，只有 per-IP（共享口令场景下 IP 不等于用户）。

**为什么仍然值得做**：它把一个"已知缺陷"变成了
"有对照数据、有降级路径、有失败模式说明"的工程结论。
面试官能追问的每一层，都有代码和数字接着。

---

## 7. 简历 bullet（可直接粘贴）

> 限流从进程内迁到 Redis：ZSET + Lua 实现原子滑动窗口，时间取 Redis `TIME`
> 避免多 worker 时钟漂移；2 worker 压测 100 请求，修复前 200×40（额度翻倍），
> 修复后 200×20，与单 worker 一致；Redis 故障自动降级进程内并上报 degraded。

一句话版（口头）：

> 我把限流从进程内存搬到 Redis，用 Lua 保证原子性、用 Redis TIME 统一时钟；
> 同一脚本复测，2 个 worker 下通过数从 40 回到 20。

---

## 8. 下一步（如果继续演进）

1. `register_script` + EVALSHA（或 Redis Functions），去掉每请求脚本传输；
2. 加 `Retry-After`，同步改测试与话术；
3. 两级限流：本地令牌桶预检 → Redis 精确配额；
4. 指标：命中/拒绝/降级次数、p99 判定耗时，接 Prometheus；
5. 按用户维度限流（需要用户体系，当前是共享口令）。
