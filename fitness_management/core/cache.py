"""Redis 缓存、分布式锁与计数器 —— 全部带「Redis 不可用」时的自动降级。

为什么必须能降级
----------------
这个项目要能在任何一台机器上 clone 下来直接跑：评审、答辩、演示，
未必有 Redis。所以这里提供的每一项能力，在 Redis 连不上时都要退化成
进程内实现，而不是让接口 500。Redis 是加速器与跨进程协调者，不是业务依赖。

三类能力分别落在真实的地方：

* **分布式锁** —— 预约名额（``crud/appointment.py``）在「查占用数」与「写入」之间
  没有任何互斥，并发时两个请求都读到「还有名额」，容量 1 的课能约进 2 个人。
* **计数器** —— 登录接口原先没有任何失败次数限制，可以无限次试密码。
* **JSON 缓存** —— 扣子（Coze）的 access_token 要发一次外部 HTTP 才能换到，
  原来只缓存在进程内的字典里，进程一重启就全丢、多 worker 之间也不共享。

熔断
----
Redis 挂掉时，如果每个请求都去连一次、等一次超时，接口会从「慢」变成「卡死」。
所以连接失败后进入熔断窗口（``REDIS_BREAKER_SECONDS``），窗口内直接走内存实现，
不再尝试连接；窗口结束后下一次真实调用会自动重试，成功即恢复。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Optional

from .config import settings

# 用 uvicorn 的 logger：项目默认的 logging 只放行 WARNING，
# Redis 连上/降级这类 INFO 会被咽掉，出了问题反而看不见。
logger = logging.getLogger("uvicorn.error")

try:  # 没装 redis 包时也要能启动（降级到进程内实现）
    from redis.asyncio import Redis
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover - 依赖缺失只影响缓存能力
    Redis = None  # type: ignore[assignment]

    class RedisError(Exception):  # type: ignore[no-redef]
        """占位：让下面的 except 分支在没装 redis 时依然成立。"""


# 释放锁时必须「先比对 token 再删」：锁可能已经过期并被别的请求拿到，
# 直接 DEL 会把人家的锁删掉。
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# 进程内降级存储的容量上限：缓存只用于加速，撑满内存比缓存穿透更糟。
_MEMORY_MAX_KEYS = 2000

_client: Optional["Redis"] = None
_breaker_until = 0.0
_memory: dict[str, tuple[float, Any]] = {}
_memory_locks: dict[str, asyncio.Lock] = {}
_stats = {"hit": 0, "miss": 0, "error": 0, "fallback": 0}


class LockTimeout(RuntimeError):
    """在 wait 时间内没能拿到锁。调用方应转成 409/503，而不是继续执行。"""


def _now() -> float:
    return time.monotonic()


def _key(name: str) -> str:
    return f"{settings.REDIS_KEY_PREFIX}{name}"


def is_enabled() -> bool:
    """是否配置并安装了 Redis。空 REDIS_URL 或 REDIS_ENABLED=false 表示只用内存实现。"""
    return bool(settings.REDIS_ENABLED and settings.REDIS_URL and Redis is not None)


def _mask_url(url: str) -> str:
    """日志里不打印密码：``redis://:secret@host:6379/0`` → ``redis://host:6379/0``。"""
    if "@" not in url:
        return url
    scheme, _, tail = url.partition("://")
    return f"{scheme}://{tail.split('@', 1)[1]}"


async def init_cache() -> bool:
    """建立连接池并做一次 ping。返回是否真的连上了。"""
    global _client
    if not is_enabled():
        logger.info("Redis 未启用（或未安装 redis 包），缓存与锁使用进程内实现")
        return False

    try:
        client = Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            # 固定 RESP2：redis-py 默认先发 HELLO 走 RESP3，
            # 而 5.x 及更老的 Redis 没有 HELLO 命令，握手会直接失败。
            protocol=2,
            socket_connect_timeout=settings.REDIS_TIMEOUT,
            socket_timeout=settings.REDIS_TIMEOUT,
            health_check_interval=30,
        )
        await asyncio.wait_for(client.ping(), timeout=settings.REDIS_TIMEOUT * 4)
    except Exception as exc:  # noqa: BLE001 - 连不上不是致命错误
        logger.warning("Redis 连接失败，降级为进程内实现：%s", exc)
        _client = None
        return False

    _client = client
    logger.info("Redis 已连接：%s", _mask_url(settings.REDIS_URL))
    return True


async def close_cache() -> None:
    """关闭连接池。进程退出时由 lifespan 调用。"""
    global _client
    client, _client = _client, None
    if client is not None:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


def _client_or_none() -> Optional["Redis"]:
    """当前可用的连接。熔断窗口内返回 None，让调用方直接走内存实现。"""
    if _client is None or _now() < _breaker_until:
        return None
    return _client


def _trip(exc: Exception) -> None:
    """记录一次失败并进入熔断窗口。"""
    global _breaker_until
    _stats["error"] += 1
    _breaker_until = _now() + settings.REDIS_BREAKER_SECONDS
    logger.warning(
        "Redis 调用失败，%s 秒内降级为进程内实现：%s",
        settings.REDIS_BREAKER_SECONDS,
        exc,
    )


def _mem_get(key: str) -> Any:
    item = _memory.get(key)
    if item is None:
        return None
    expire_at, value = item
    if expire_at and expire_at <= _now():
        _memory.pop(key, None)
        return None
    return value


def _mem_set(key: str, value: Any, ttl: float) -> None:
    if len(_memory) >= _MEMORY_MAX_KEYS:
        # 先清过期的；还满就丢掉最早写入的那一批（dict 保持插入顺序）
        for k in [k for k, (exp, _) in _memory.items() if exp and exp <= _now()]:
            _memory.pop(k, None)
        while len(_memory) >= _MEMORY_MAX_KEYS:
            _memory.pop(next(iter(_memory)), None)
    _memory[key] = (_now() + ttl if ttl else 0.0, value)


async def get_json(name: str, default: Any = None) -> Any:
    """读缓存。Redis 可用时只信 Redis；不可用时读进程内副本。"""
    key = _key(name)
    client = _client_or_none()
    if client is not None:
        try:
            raw = await client.get(key)
        except Exception as exc:  # noqa: BLE001
            _trip(exc)
        else:
            if raw is None:
                _stats["miss"] += 1
                return default
            _stats["hit"] += 1
            try:
                return json.loads(raw)
            except (TypeError, ValueError):
                return default

    cached = _mem_get(key)
    if cached is None:
        _stats["miss"] += 1
        return default
    _stats["hit"] += 1
    return json.loads(cached)


async def set_json(name: str, value: Any, ttl: int = 60) -> None:
    """写缓存。驻留时间由 ttl（秒）决定，没有「永不过期」这种写法。

    同时写一份进程内副本：Redis 抖动时还能命中最近写过的值，
    代价是可能读到比 Redis 更旧的数据 —— 缓存允许旧，不允许阻塞业务。
    """
    key = _key(name)
    payload = json.dumps(value, ensure_ascii=False, default=str)
    _mem_set(key, payload, ttl)

    client = _client_or_none()
    if client is None:
        return
    try:
        await client.set(key, payload, ex=max(1, int(ttl)))
    except Exception as exc:  # noqa: BLE001
        _trip(exc)


async def delete(*names: str) -> None:
    """删缓存（写操作后主动失效用）。"""
    keys = [_key(name) for name in names]
    for key in keys:
        _memory.pop(key, None)

    client = _client_or_none()
    if client is None or not keys:
        return
    try:
        await client.delete(*keys)
    except Exception as exc:  # noqa: BLE001
        _trip(exc)


async def delete_prefix(prefix: str) -> int:
    """按前缀批量删除，返回删掉的条数。用 SCAN 而不是 KEYS —— KEYS 会阻塞整个 Redis。"""
    full = _key(prefix)
    removed = 0
    for key in [k for k in list(_memory) if k.startswith(full)]:
        _memory.pop(key, None)
        removed += 1

    client = _client_or_none()
    if client is None:
        return removed
    try:
        batch: list[str] = []
        async for key in client.scan_iter(match=f"{full}*", count=200):
            batch.append(key)
            if len(batch) >= 200:
                removed += await client.delete(*batch)
                batch.clear()
        if batch:
            removed += await client.delete(*batch)
    except Exception as exc:  # noqa: BLE001
        _trip(exc)
    return removed


async def incr(name: str, window: int) -> int:
    """固定窗口计数：window 秒内的第几次调用，返回当前次数。

    用来做登录失败次数限制。窗口从第一次计数开始算，不做滑动窗口 ——
    对「防暴力破解」够用，而且只占一个 key。
    """
    key = _key(name)
    client = _client_or_none()
    if client is not None:
        try:
            async with client.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.ttl(key)
                count, ttl = await pipe.execute()
            if ttl is None or ttl < 0:
                # 第一次计数（或 key 没有过期时间）时补上窗口，否则计数永远不会归零
                await client.expire(key, window)
            _stats["hit"] += 1
            return int(count)
        except Exception as exc:  # noqa: BLE001
            _trip(exc)

    _stats["fallback"] += 1
    count, reset_at = _mem_get(key) or (0, _now() + window)
    if reset_at <= _now():
        count, reset_at = 0, _now() + window
    count += 1
    _mem_set(key, (count, reset_at), window)
    return count


async def count(name: str) -> int:
    """读当前计数，不存在返回 0。"""
    key = _key(name)
    client = _client_or_none()
    if client is not None:
        try:
            return int(await client.get(key) or 0)
        except Exception as exc:  # noqa: BLE001
            _trip(exc)
    cached = _mem_get(key)
    return int(cached[0]) if cached else 0


async def reset(name: str) -> None:
    """计数归零（登录成功后调用）。"""
    await delete(name)


async def ttl_of(name: str) -> int:
    """剩余存活秒数，不存在返回 0。用于告诉用户「还有多久能再试」。"""
    key = _key(name)
    client = _client_or_none()
    if client is not None:
        try:
            return max(0, int(await client.ttl(key)))
        except Exception as exc:  # noqa: BLE001
            _trip(exc)
    cached = _mem_get(key)
    if not cached:
        return 0
    return max(0, int(cached[1] - _now())) if cached[1] else 0


@asynccontextmanager
async def lock(name: str, ttl: float = 10.0, wait: float = 3.0):
    """互斥锁：拿不到就在 wait 秒内重试，超时抛 :class:`LockTimeout`。

    ``ttl`` 是锁的自动过期时间（防止持锁进程崩了把资源永久锁死），
    必须明显大于临界区的最长执行时间；本项目里临界区只有几次数据库往返，
    10 秒足够。

    降级时用进程内的 ``asyncio.Lock``，**只在本进程内互斥**：
    uvicorn 单 worker 下等价，多 worker 就只能靠数据库约束兜底了 ——
    所以缓存锁永远只是「降低冲突概率」，真正的一致性仍由数据库事务保证。
    """
    key = _key(f"lock:{name}")
    token = uuid.uuid4().hex
    client = _client_or_none()
    acquired_on_redis = False

    if client is not None:
        deadline = _now() + wait
        while True:
            try:
                ok = await client.set(key, token, nx=True, px=max(1, int(ttl * 1000)))
            except Exception as exc:  # noqa: BLE001
                _trip(exc)
                client = None
                break
            if ok:
                acquired_on_redis = True
                break
            if _now() >= deadline:
                raise LockTimeout(f"等待锁「{name}」超时（{wait} 秒）")
            await asyncio.sleep(0.05)

    if acquired_on_redis:
        try:
            yield True
        finally:
            try:
                await _client.eval(_RELEASE_LOCK_SCRIPT, 1, key, token)  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                _trip(exc)
        return

    # 降级：进程内互斥
    _stats["fallback"] += 1
    mutex = _memory_locks.setdefault(key, asyncio.Lock())
    try:
        await asyncio.wait_for(mutex.acquire(), timeout=wait)
    except asyncio.TimeoutError:
        raise LockTimeout(f"等待锁「{name}」超时（{wait} 秒）") from None
    try:
        yield False
    finally:
        mutex.release()


async def status() -> dict:
    """给运维/演示看的实时状态：连没连上、有多少 key、命中率、是否在熔断。"""
    client = _client_or_none()
    info: dict[str, Any] = {
        "enabled": is_enabled(),
        "connected": False,
        "mode": "memory",
        "server_version": None,
        "db_keys": 0,
        "memory_keys": len(_memory),
        "breaker_active": _now() < _breaker_until,
        "url": _mask_url(settings.REDIS_URL),
        "key_prefix": settings.REDIS_KEY_PREFIX,
    }
    if client is not None:
        try:
            info["server_version"] = (await client.info("server")).get("redis_version")
            info["db_keys"] = await client.dbsize()
            info["connected"] = True
            info["mode"] = "redis"
        except Exception as exc:  # noqa: BLE001
            _trip(exc)

    total = _stats["hit"] + _stats["miss"]
    info["stats"] = {
        **_stats,
        "hit_rate": round(_stats["hit"] / total, 3) if total else 0.0,
    }
    return info
