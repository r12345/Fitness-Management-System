# Redis 接入说明：接在哪、为什么接、为什么不接

## 一、结论先写

这个项目的读写量很小（课程 7 门、会员十来个、预约二十来条），**大部分接口不需要缓存**。
所以这次只接了三个「不加就真的会出问题」的地方，其余一律没碰。

| 位置 | 用 Redis 做什么 | 不加会怎样 |
| --- | --- | --- |
| `crud/appointment.py` 预约下单 | 按课程加分布式锁，锁内重新数名额 | **超卖**：容量 1 的课能被约进 2 个人（实测复现，见第五节） |
| `api/v1/auth.py` 登录 | 失败次数计数（8 次 / 5 分钟） | 可以拿一个账号无限次试密码，没有任何防护 |
| `core/coze.py` 扣子令牌 | 缓存 access_token（TTL 跟随令牌有效期） | 每次都要签一次 RS256 + 发一次外部 HTTP；重启即失效、多 worker 不共享 |

**故意没有加**的地方（以及为什么）：

| 候选 | 实测数据 | 结论 |
| --- | --- | --- |
| 课程 / 会员 / 预约列表缓存 | 接口 5.8 ~ 26 ms，SQL 2~4 条 | 收益 < 10 ms，却要维护一堆失效点，容易读到旧数据 —— 不值 |
| 排课派生（`sync_course_schedules`）节流 | 单次 4 条 SQL / 约 24 ms | 只省几毫秒，副作用是「排课状态最多延迟 10 秒才更新」，用户能看见 —— 不值 |
| 系统日志列表缓存 | 10.9 ms | 日志只增不减、筛选组合多，命中率低、失效逻辑复杂 —— 不值 |

一句话：**数据量上来之前，加缓存是给未来的自己挖坑**。等真到万级数据，`core/cache.py` 的
`get_json / set_json` 已经在，接上就是几行的事。

---

## 二、基础设施：`fitness_management/core/cache.py`

对外只有几组函数：

| 函数 | 用途 |
| --- | --- |
| `init_cache()` / `close_cache()` | 启动建连接、退出关连接（由 `core/lifespan.py` 调用） |
| `lock(name, ttl, wait)` | 异步上下文管理器形式的互斥锁，拿不到抛 `LockTimeout` |
| `incr(name, window)` / `count()` / `reset()` / `ttl_of()` | 固定窗口计数，做登录限流 |
| `get_json()` / `set_json()` / `delete()` / `delete_prefix()` | 带 TTL 的 JSON 缓存 |
| `status()` | 运行状态：连没连上、多少 key、命中率、是否在熔断 |

### 三条硬性设计

1. **一定要能降级。** 演示 / 答辩 / 换台机器，未必有 Redis。连不上时全部退回进程内实现
   （`dict` + `asyncio.Lock`），服务照常启动、功能照常可用 —— 只是锁只在单进程内有效。
2. **一定要熔断。** Redis 挂了以后，如果每个请求都去连一次、等一次超时，接口会从「慢」变成
   「卡死」。连接失败一次就进入 10 秒熔断窗口，窗口内直接走内存实现，窗口结束后自动重试。
   实测：停掉 Redis 后第一次请求 69 ms，之后与平常无异；Redis 活过来后下一次调用自动恢复。
3. **一定要短超时。** `socket_timeout = 0.5s`，宁可这次不用缓存，也不让业务等它。

### 连接串与开关

`.env` 里配置，全部有默认值，不配也能跑：

```ini
REDIS_URL=redis://127.0.0.1:6379/0
REDIS_ENABLED=true          # 置 false 强制只用进程内实现
REDIS_KEY_PREFIX=gym:       # 避免和同一台 Redis 上的其它项目撞名
REDIS_TIMEOUT=0.5
REDIS_BREAKER_SECONDS=10.0
LOGIN_FAIL_LIMIT=8
LOGIN_FAIL_WINDOW_SECONDS=300
```

---

## 三、怎么把 Redis 跑起来（Windows）

项目根目录下已经放了 Windows 版 Redis（`.redis/`，已被 `.gitignore` 忽略，不会进仓库）：

```bat
cd .redis
redis-server.exe --port 6379 --bind 127.0.0.1 --save "" --appendonly no
```

`--save ""` 关掉 RDB 落盘：这里的 Redis 只缓存令牌和计数，丢了无所谓，
不让它写磁盘反而更省事。要确认活着：

```bat
.redis\redis-cli.exe ping     :: 回 PONG 就对了
```

Docker 或云上更简单：

```bash
docker run -d -p 6379:6379 --name gym-redis redis:7-alpine
```

> 版本兼容：`.redis/` 里是 3.0.504（老版本，但没有 HELLO 命令）。
> `cache.py` 固定用 **RESP2 协议**连接，正是为了兼容它 —— 新老 Redis 都吃。

---

## 四、验证方式

```bash
# 1) 启动日志里应该出现这一行
#    INFO:  Redis 已连接：redis://127.0.0.1:6379/0
python -m uvicorn fitness_management.main:app --port 8001 --log-level info

# 2) 运行时状态（超级管理员）
curl -H "Authorization: Bearer <admin token>" http://127.0.0.1:8001/api/v1/system/cache/status
#    {"mode":"redis","connected":true,"server_version":"3.0.504",
#     "stats":{"hit":9,"miss":0,"error":1,"fallback":13,"hit_rate":1.0}, ...}
```

`stats` 里几个字段的含义：`error` = Redis 调用失败次数，`fallback` = 走了进程内实现的次数，
`breaker_active` = 当前是否处于熔断窗口。**排障时先看这个接口**，比猜快得多。

---

## 五、这次踩到的三个坑（都有代码注释）

### 1. 加了锁还是超卖 —— 事务快照比锁更早

第一版只把「查名额 → 插入」包进锁里，实测 5 个人抢 1 个名额，**5 单全成功**。
原因不是锁没生效，而是 **MySQL 默认 REPEATABLE READ**：请求开头读会员、读课程时事务就建好了
快照，锁内再用同一个快照 `count(*)，看到的永远是「上一个持锁者提交之前」的数据。

修法：锁内先 `commit()` 结束旧事务，再数名额，并且**提交也必须发生在锁内** ——
否则锁一释放，下一个请求重新数的时候本事务还没提交，照样数不到。

> 这条对面试很实用：分布式锁只负责「串行化」，能不能「看见」别人的写入是事务隔离级别的事，
> 两者缺一不可。

### 2. 锁的释放必须校验 token

锁可能已经过期并被别人拿到，直接 `DEL` 会把人家的锁删掉。所以释放走一段 Lua：
`if get(key) == token then del(key)`。

### 3. redis-py 默认协议连不上老 Redis

redis-py 8.x 建连时先发 `HELLO` 切 RESP3，而 5.x 及更老的 Redis 没有这个命令，
报 `unknown command 'HELLO'`。`from_url(..., protocol=2)` 固定 RESP2 即可。

---

## 六、改动清单

| 文件 | 改动 |
| --- | --- |
| `core/cache.py` | **新增**。Redis 客户端、降级、熔断、锁、计数、状态 |
| `core/config.py` | 新增 `REDIS_*` 与 `LOGIN_FAIL_*` 配置项 |
| `core/lifespan.py` | 启动建连、退出释放（连不上只打 warning，不拦启动） |
| `crud/appointment.py` | 预约下单加按课程维度的锁；锁内先提交再数名额 |
| `api/v1/auth.py` | 登录失败限流（`429` + 中文提示，前端拦截器已能显示 `detail`） |
| `core/coze.py` | 令牌缓存从进程内字典迁到 `cache`（顺带跨进程、跨重启） |
| `api/v1/system.py` | 新增 `GET /system/cache/status`（admin） |
| `requirements.txt` / `.env.example` | 补 `redis` 依赖与配置说明 |
| `.gitignore` | 忽略 `.redis/` |

回归：`verify_fixes` 89 条、`verify_round8/9/13` 全过，`check_layering` 全过。
新增脚本 `scripts/verify_redis.py`（5 项）、`scripts/verify_degrade.py`（3 项）验证锁与降级。
