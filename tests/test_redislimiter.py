"""Redis 分布式限流测试（真实 Redis 不可用时自动跳过；另含 fail-open 降级测试）。"""

import pytest


def _redis_available() -> bool:
    try:
        import redis

        r = redis.Redis.from_url("redis://127.0.0.1:6379/0", protocol=2)
        r.ping()
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _redis_available(), reason="redis 不可用")
def test_redis_rate_limiter():
    from polygate.redislimiter import RedisRateLimiter

    rl = RedisRateLimiter("redis://127.0.0.1:6379/0")
    key = f"polygate-test:{id(object())}"
    # burst=1、极低 rate：第一次放行，第二次被限
    assert rl.allow(key, 0.01, 1.0) is True
    assert rl.allow(key, 0.01, 1.0) is False


def test_redis_rate_limiter_fail_open():
    """连接不可达时 fail-open（放行），保证网关可用性优先。"""
    from polygate.redislimiter import RedisRateLimiter

    rl = RedisRateLimiter("redis://127.0.0.1:1/0")  # 端口无服务
    assert rl.allow("k", 10.0, 1.0) is True
    result = rl.reserve_quota(
        "k",
        daily_key="polygate:test:daily:k",
        monthly_key="polygate:test:monthly:k",
        daily_limit=1,
        monthly_limit=1,
        daily_ttl=60,
        monthly_ttl=60,
    )
    assert result["available"] is False


@pytest.mark.skipif(not _redis_available(), reason="redis 不可用")
def test_redis_quota_is_atomic_for_daily_and_monthly_limits():
    from polygate.redislimiter import RedisRateLimiter

    rl = RedisRateLimiter("redis://127.0.0.1:6379/0")
    suffix = str(id(object()))
    daily_key = f"polygate:test:quota:daily:{suffix}"
    monthly_key = f"polygate:test:quota:monthly:{suffix}"
    try:
        first = rl.reserve_quota(
            "test",
            daily_key=daily_key,
            monthly_key=monthly_key,
            daily_limit=2,
            monthly_limit=3,
            daily_ttl=60,
            monthly_ttl=60,
        )
        second = rl.reserve_quota(
            "test",
            daily_key=daily_key,
            monthly_key=monthly_key,
            daily_limit=2,
            monthly_limit=3,
            daily_ttl=60,
            monthly_ttl=60,
        )
        third = rl.reserve_quota(
            "test",
            daily_key=daily_key,
            monthly_key=monthly_key,
            daily_limit=2,
            monthly_limit=3,
            daily_ttl=60,
            monthly_ttl=60,
        )
        assert first["allowed"] and second["allowed"]
        assert not third["allowed"] and "daily quota" in third["reason"]
        assert third["daily"] == 2 and third["monthly"] == 2
    finally:
        rl._redis.delete(daily_key, monthly_key)
        rl.close()
