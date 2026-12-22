"""
Test runner that isolates Redis (Step 12).

Banking services now publish real-time notifications through the channel layer.
Without isolation, running the tests would broadcast test events to the REAL
project group (prefix "bankpractice:channels") - and to any staff WebSocket
connected to the dev server at that moment.

This runner gives the whole test run its own random Redis key prefix and, at
the end, deletes only keys that start with it. It never runs FLUSHDB/FLUSHALL.
"""

import uuid

from django.conf import settings
from django.test.runner import DiscoverRunner
from django.test.utils import override_settings

TEST_CHANNEL_PREFIX = f"bankpractice:test:{uuid.uuid4().hex[:12]}"
# Step 14F.1: the cache (Redis database 1) also gets its own per-run prefix.
TEST_CACHE_PREFIX = f"hamro_bank:test:{uuid.uuid4().hex[:12]}"
REDIS_BACKEND = "channels_redis.core.RedisChannelLayer"


def isolated_channel_layers(prefix=TEST_CHANNEL_PREFIX):
    layers = {name: {**cfg, "CONFIG": dict(cfg.get("CONFIG", {}))} for name, cfg in settings.CHANNEL_LAYERS.items()}
    for cfg in layers.values():
        if cfg["BACKEND"] == REDIS_BACKEND:
            cfg["CONFIG"]["prefix"] = prefix
    return layers


def delete_keys_with_prefix(prefix=TEST_CHANNEL_PREFIX):
    """Delete ONLY keys starting with this prefix. Returns how many were deleted."""
    if settings.CHANNEL_LAYERS["default"]["BACKEND"] != REDIS_BACKEND:
        return 0
    import redis
    client = redis.Redis.from_url(settings.REDIS_URL)
    try:
        keys = list(client.scan_iter(match=f"{prefix}*", count=500))
        return client.delete(*keys) if keys else 0
    finally:
        client.close()


def isolated_caches(prefix=TEST_CACHE_PREFIX):
    caches = {name: dict(cfg) for name, cfg in settings.CACHES.items()}
    for cfg in caches.values():
        cfg["KEY_PREFIX"] = prefix
    return caches


def delete_cache_keys_with_prefix(prefix=TEST_CACHE_PREFIX):
    """Delete ONLY cache keys starting with this prefix (never FLUSHDB). Returns how many were deleted."""
    cfg = settings.CACHES["default"]
    if not cfg["BACKEND"].endswith("RedisCache"):
        return 0
    import redis
    client = redis.Redis.from_url(cfg["LOCATION"], socket_connect_timeout=1, socket_timeout=2)
    try:
        keys = list(client.scan_iter(match=f"{prefix}:*", count=500))
        return client.delete(*keys) if keys else 0
    except redis.exceptions.RedisError:
        return 0
    finally:
        client.close()


class IsolatedRedisTestRunner(DiscoverRunner):

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._channel_override = override_settings(CHANNEL_LAYERS=isolated_channel_layers())
        self._channel_override.enable()
        self._cache_override = override_settings(CACHES=isolated_caches())
        self._cache_override.enable()

    def teardown_test_environment(self, **kwargs):
        try:
            delete_keys_with_prefix()
            delete_cache_keys_with_prefix()
        finally:
            self._cache_override.disable()
            self._channel_override.disable()
            super().teardown_test_environment(**kwargs)
