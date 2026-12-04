"""Redis 分布式令牌桶限流（可选后端）。

使用 Lua 脚本保证原子性；Redis 不可用时 fail-open（放行），避免拖垮网关。
"""

from __future__ import annotations

import threading
import time

_TOKEN_BUCKET_SCRIPT = """
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens'))
local updated = tonumber(redis.call('HGET', KEYS[1], 'updated'))
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
if tokens == nil then tokens = burst end
if updated == nil then updated = now end
tokens = math.min(burst, tokens + (now - updated) * rate)
local allowed = 0
if tokens >= cost then
    tokens = tokens - cost
    allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated', now)
redis.call('EXPIRE', KEYS[1], 120)
return allowed
"""

_QUOTA_SCRIPT = """
local daily = tonumber(redis.call('GET', KEYS[1]) or '0')
local monthly = tonumber(redis.call('GET', KEYS[2]) or '0')
local daily_limit = tonumber(ARGV[1])
local monthly_limit = tonumber(ARGV[2])
local daily_ttl = tonumber(ARGV[3])
local monthly_ttl = tonumber(ARGV[4])

if daily_limit > 0 and daily >= daily_limit then
    return {0, daily, monthly, 1}
end
if monthly_limit > 0 and monthly >= monthly_limit then
    return {0, daily, monthly, 2}
end

if daily_limit > 0 then
    daily = redis.call('INCR', KEYS[1])
    if daily == 1 then redis.call('EXPIRE', KEYS[1], daily_ttl) end
end
if monthly_limit > 0 then
    monthly = redis.call('INCR', KEYS[2])
    if monthly == 1 then redis.call('EXPIRE', KEYS[2], monthly_ttl) end
end

return {1, daily, monthly, 0}
"""


class RedisRateLimiter:
    def __init__(self, url: str):
        import redis  # 延迟导入，未安装 redis 包时不影响其它功能

        self._redis = redis.Redis.from_url(
            url,
            decode_responses=False,
            protocol=2,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            health_check_interval=30,
        )
        self._script = self._redis.register_script(_TOKEN_BUCKET_SCRIPT)
        self._quota_script = self._redis.register_script(_QUOTA_SCRIPT)
        self._health_lock = threading.Lock()
        self._failures = 0
        self._degraded_since: float | None = None
        self._last_success: float | None = None
        self._last_error = ""

    def _record_success(self) -> None:
        with self._health_lock:
            self._degraded_since = None
            self._last_success = time.time()

    def _record_failure(self, operation: str, exc: Exception) -> None:
        with self._health_lock:
            self._failures += 1
            if self._degraded_since is None:
                self._degraded_since = time.time()
            self._last_error = f"{operation}:{type(exc).__name__}"[:160]

    def health_snapshot(self) -> dict:
        with self._health_lock:
            degraded_since = self._degraded_since
            return {
                "backend": "redis",
                "available": degraded_since is None,
                "degraded_since": degraded_since,
                "degraded_seconds": (
                    round(time.time() - degraded_since, 3)
                    if degraded_since is not None
                    else 0.0
                ),
                "failures": self._failures,
                "last_success": self._last_success,
                "last_error": self._last_error,
            }

    def allow(self, key: str, rate: float, burst: float, cost: float = 1.0) -> bool:
        try:
            result = self._script(
                keys=[f"polygate:rl:{key}"],
                args=[rate, burst, time.time(), max(0.0, float(cost))],
            )
            self._record_success()
            return bool(int(result))
        except Exception as exc:
            # Redis 故障时降级放行，保证网关可用性优先
            self._record_failure("allow", exc)
            return True

    def reserve_quota(
        self,
        key: str,
        *,
        daily_key: str,
        monthly_key: str,
        daily_limit: int,
        monthly_limit: int,
        daily_ttl: int,
        monthly_ttl: int,
    ) -> dict:
        """Atomically check both period limits and increment only if both pass.

        ``available=False`` means Redis failed. Callers must then use their
        documented local fallback; an unavailable Redis never blocks traffic.
        """
        try:
            result = self._quota_script(
                keys=[daily_key, monthly_key],
                args=[
                    max(0, int(daily_limit)),
                    max(0, int(monthly_limit)),
                    max(1, int(daily_ttl)),
                    max(1, int(monthly_ttl)),
                ],
            )
            self._record_success()
            allowed, daily, monthly, reason_code = [int(value) for value in result[:4]]
            reason = ""
            if reason_code == 1:
                reason = f"client daily quota exceeded ({daily}/{daily_limit})"
            elif reason_code == 2:
                reason = f"client monthly quota exceeded ({monthly}/{monthly_limit})"
            return {
                "available": True,
                "allowed": bool(allowed),
                "daily": daily,
                "monthly": monthly,
                "reason": reason,
                "key": key,
            }
        except Exception as exc:
            self._record_failure("reserve_quota", exc)
            return {
                "available": False,
                "allowed": True,
                "daily": 0,
                "monthly": 0,
                "reason": "",
                "key": key,
            }

    def close(self) -> None:
        self._redis.close()
