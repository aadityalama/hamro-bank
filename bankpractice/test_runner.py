"""
Test runner that isolates Redis (Step 12).

Banking services now publish real-time notifications through the channel layer.
Without isolation, running the tests would broadcast test events to the REAL
project group (prefix "bankpractice:channels") - and to any staff WebSocket
connected to the dev server at that moment.

This runner gives the whole test run its own random Redis key prefix and, at
the end, deletes only keys that start with it. It never runs FLUSHDB/FLUSHALL.
The same applies to the cache (Step 14F.1) and to Celery and the Celery lab (Step 14F.2).
"""

import shutil
import tempfile
import uuid

from django.conf import settings
from django.test.runner import DiscoverRunner
from django.test.utils import override_settings

TEST_CHANNEL_PREFIX = f"bankpractice:test:{uuid.uuid4().hex[:12]}"
# Step 14F.1: the cache (Redis database 1) also gets its own per-run prefix.
TEST_CACHE_PREFIX = f"hamro_bank:test:{uuid.uuid4().hex[:12]}"
REDIS_BACKEND = "channels_redis.core.RedisChannelLayer"
# Step 14F.2: Celery (broker = Redis database 2, results = database 3) gets a per-run key prefix, lab prefix,
# queue and artifact folder. A test worker started by the tests consumes ONLY this queue.
TEST_CELERY_RUN = uuid.uuid4().hex[:12]
TEST_CELERY_BASE = f"hamro_bank:test:{TEST_CELERY_RUN}"
TEST_CELERY_KEY_PREFIX = f"{TEST_CELERY_BASE}:celery:"
TEST_CELERY_LAB_PREFIX = f"{TEST_CELERY_BASE}:celerylab"
TEST_CELERY_QUEUE = f"hamro_bank.test.{TEST_CELERY_RUN}"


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


def isolated_celery_settings(artifact_dir):
    return {
        "CELERY_KEY_PREFIX": TEST_CELERY_KEY_PREFIX,
        "CELERY_BROKER_TRANSPORT_OPTIONS": {**settings.CELERY_BROKER_TRANSPORT_OPTIONS, "global_keyprefix": TEST_CELERY_KEY_PREFIX},
        "CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS": {**settings.CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS,
                                                    "global_keyprefix": TEST_CELERY_KEY_PREFIX},
        "CELERY_TASK_DEFAULT_QUEUE": TEST_CELERY_QUEUE,
        "CELERY_LAB_QUEUE": TEST_CELERY_QUEUE,
        "CELERY_LAB_PREFIX": TEST_CELERY_LAB_PREFIX,
        "CELERY_LAB_ARTIFACT_DIR": artifact_dir,
    }


def apply_celery_settings_to_app(values):
    """The Celery app copies Django settings once; give it the test values before anything is sent."""
    from bankpractice.celery import app
    app.conf.update(broker_transport_options=values["CELERY_BROKER_TRANSPORT_OPTIONS"],
                    result_backend_transport_options=values["CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS"],
                    task_default_queue=values["CELERY_TASK_DEFAULT_QUEUE"])
    if app._pool is not None:                      # never reuse a connection made with the real prefix
        app._pool.force_close_all()
        app._pool = None


def delete_celery_keys_with_prefix(prefix=TEST_CELERY_BASE):
    """Delete ONLY this run's Celery and lab keys (databases 2 and 3; never FLUSHDB). Returns how many were deleted."""
    import redis
    deleted = 0
    for url in {settings.CELERY_BROKER_URL, settings.CELERY_RESULT_BACKEND}:
        client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=2)
        try:
            keys = list(client.scan_iter(match=f"{prefix}:*", count=500))
            deleted += client.delete(*keys) if keys else 0
        except redis.exceptions.RedisError:
            pass
        finally:
            client.close()
    return deleted


class IsolatedRedisTestRunner(DiscoverRunner):

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._channel_override = override_settings(CHANNEL_LAYERS=isolated_channel_layers())
        self._channel_override.enable()
        self._cache_override = override_settings(CACHES=isolated_caches())
        self._cache_override.enable()
        self._celery_artifacts = tempfile.mkdtemp(prefix="hamro-celery-lab-test-")
        celery_values = isolated_celery_settings(self._celery_artifacts)
        self._celery_override = override_settings(**celery_values)
        self._celery_override.enable()
        apply_celery_settings_to_app(celery_values)

    def teardown_test_environment(self, **kwargs):
        try:
            delete_keys_with_prefix()
            delete_cache_keys_with_prefix()
            delete_celery_keys_with_prefix()
            shutil.rmtree(self._celery_artifacts, ignore_errors=True)
        finally:
            self._celery_override.disable()
            self._cache_override.disable()
            self._channel_override.disable()
            super().teardown_test_environment(**kwargs)
