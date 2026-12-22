"""
Redis Caching & Performance Lab (Step 14F.1).

A classroom practical for the cache-aside pattern. Everything here is ISOLATED:

  * Demo data lives in PostgreSQL TEMPORARY tables (pg_temp.cache_lab_*). A temporary table
    exists only for the current database connection, so it disappears after the request and
    can never touch account_account or account_transaction. No migration is needed.
  * Cache keys live in the dedicated lab namespace "lab:cache:u<user id>:..." inside the
    project cache (Redis database 1, KEY_PREFIX hamro_bank:cache). Every key has a TTL.
    "Clear" deletes exactly these named keys. This module never calls cache.clear(), which
    on Redis would run FLUSHDB.
  * PostgreSQL stays the source of truth. The banking services (deposit, withdrawal, transfer)
    never read this cache; authentication and permissions are never cached either.

Every number shown in the lab is measured here with time.perf_counter(); nothing is estimated.
"""

import logging
import statistics
import time
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

logger = logging.getLogger(__name__)

DEMO_ROWS = 60_000          # rows in the temporary "branch transactions" table
DEMO_BRANCHES = 25
DEMO_START_BALANCE = Decimal("1000.00")
COMPARE_RUNS = 5            # repetitions per side in "Compare performance" (median reported)
EXPIRY_DEMO_TTL = 2         # seconds, for "Test cache expiration"
EXPIRY_DEMO_WAIT = 2.3      # seconds the expiration demo waits (> EXPIRY_DEMO_TTL)
PING_TTL = 5
UNREACHABLE_REDIS = "redis://127.0.0.1:1/1"  # port 1: nothing listens there (failure demo)

ACTIONS = ("without_cache", "with_cache", "compare", "clear", "expiration", "invalidation",
           "rollback", "failure", "reset")


def lab_cache():
    return caches["default"]


def lab_ttl():
    return int(settings.CACHE_LAB_TTL)


class LabKeys:
    """The ONLY cache keys this lab reads or writes, all inside lab:cache:u<user id>:."""

    def __init__(self, user_id):
        base = f"lab:cache:u{int(user_id)}:"
        self.report = base + "branch_report"
        self.balance = base + "demo_balance"
        self.ping = base + "ping"

    def all(self):
        return (self.report, self.balance, self.ping)


def _ms(start):
    return round((time.perf_counter() - start) * 1000, 3)


def _error_name(error):
    return type(error).__name__


# ---------------------------------------------------------------------------
# Isolated demo data (PostgreSQL temporary tables)
# ---------------------------------------------------------------------------

def prepare_demo_data():
    """Create this connection's temporary demo tables if needed. Returns the time it took in ms."""
    start = time.perf_counter()
    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE IF NOT EXISTS cache_lab_txn ("
                       "id integer PRIMARY KEY, branch integer NOT NULL, kind text NOT NULL, amount numeric(12,2) NOT NULL)")
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_temp.cache_lab_txn)")
        if not cursor.fetchone()[0]:
            # Deterministic rows: every run builds exactly the same data, so a cached report stays valid.
            cursor.execute(
                "INSERT INTO pg_temp.cache_lab_txn (id, branch, kind, amount) "
                "SELECT g, g %% %s + 1, (ARRAY['DEPOSIT','WITHDRAWAL','TRANSFER'])[g %% 3 + 1], ((g * 7919) %% 500000) / 100.0 "
                "FROM generate_series(1, %s) AS g", [DEMO_BRANCHES, DEMO_ROWS])
        cursor.execute("CREATE TEMP TABLE IF NOT EXISTS cache_lab_account (id integer PRIMARY KEY, balance numeric(12,2) NOT NULL)")
        cursor.execute("INSERT INTO pg_temp.cache_lab_account (id, balance) VALUES (1, %s) "
                       "ON CONFLICT (id) DO UPDATE SET balance = EXCLUDED.balance", [DEMO_START_BALANCE])
    return _ms(start)


REPORT_SQL = """
    SELECT branch, count(*),
           sum(amount) FILTER (WHERE kind = 'DEPOSIT'),
           sum(amount) FILTER (WHERE kind = 'WITHDRAWAL'),
           sum(amount) FILTER (WHERE kind = 'TRANSFER'),
           round(avg(amount), 2),
           percentile_cont(0.5) WITHIN GROUP (ORDER BY amount)
    FROM pg_temp.cache_lab_txn GROUP BY branch ORDER BY branch
"""


def _query_report():
    """The 'expensive' read: a branch report over the temporary table. Returns (rows, ms, queries)."""
    with CaptureQueriesContext(connection) as queries:
        start = time.perf_counter()
        with connection.cursor() as cursor:
            cursor.execute(REPORT_SQL)
            rows = [[str(value) for value in row] for row in cursor.fetchall()]
        elapsed = _ms(start)
    return rows, elapsed, len(queries)


def db_balance():
    with connection.cursor() as cursor:
        cursor.execute("SELECT balance FROM pg_temp.cache_lab_account WHERE id = 1")
        return str(cursor.fetchone()[0])


def _set_db_balance(amount):
    with connection.cursor() as cursor:
        cursor.execute("UPDATE pg_temp.cache_lab_account SET balance = %s WHERE id = 1", [Decimal(amount)])


# ---------------------------------------------------------------------------
# Cache-aside reads. A Redis error never breaks the page: PostgreSQL answers instead.
# ---------------------------------------------------------------------------

def _cache_get(cache, key):
    """(value, ms, error_name). value None = miss (or Redis unavailable when error_name is set)."""
    start = time.perf_counter()
    try:
        return cache.get(key), _ms(start), None
    except Exception as error:  # Redis down, timeout, ...: the caller falls back to PostgreSQL
        logger.warning("Cache lab: cache read failed (%s); using PostgreSQL.", _error_name(error))
        return None, _ms(start), _error_name(error)


def _cache_set(cache, key, value, ttl):
    try:
        cache.set(key, value, ttl)
        return None
    except Exception as error:
        logger.warning("Cache lab: cache write failed (%s).", _error_name(error))
        return _error_name(error)


def _cache_delete(cache, key):
    """Delete one lab key. Never raises: a failed invalidation must not turn a COMMITTED change into an error
    (the TTL still removes the stale value later)."""
    try:
        return bool(cache.delete(key)), None
    except Exception as error:
        logger.warning("Cache lab: cache delete failed (%s).", _error_name(error))
        return False, _error_name(error)


def read_report(cache, keys, use_cache=True, ttl=None):
    """One read of the branch report. use_cache=False = always PostgreSQL."""
    ttl = lab_ttl() if ttl is None else ttl
    result = {"outcome": "DATABASE", "redis_ms": None, "pg_ms": None, "queries": 0, "error": None, "setup_ms": None}
    if use_cache:
        payload, result["redis_ms"], result["error"] = _cache_get(cache, keys.report)
        if payload is not None:
            result.update(outcome="HIT", rows=len(payload["rows"]), value=f"{len(payload['rows'])} branches")
            return result
        result["outcome"] = "FALLBACK" if result["error"] else "MISS"
    result["setup_ms"] = prepare_demo_data()  # isolated data, built outside the measured query
    rows, result["pg_ms"], result["queries"] = _query_report()
    result.update(rows=len(rows), value=f"{len(rows)} branches")
    if use_cache and not result["error"]:
        now = time.time()
        result["error"] = _cache_set(cache, keys.report, {"rows": rows, "cached_at": now, "expires_at": now + ttl}, ttl)
    return result


def read_balance(cache, keys, ttl=None):
    """Cache-aside read of the demo account balance (temporary table). Also returns the database truth."""
    ttl = lab_ttl() if ttl is None else ttl
    value, redis_ms, error = _cache_get(cache, keys.balance)
    step = {"redis_ms": redis_ms, "pg_ms": None, "queries": 0, "error": error}
    if value is not None:
        step.update(outcome="HIT", value=value)
    else:
        with CaptureQueriesContext(connection) as queries:
            start = time.perf_counter()
            value = db_balance()
            step["pg_ms"] = _ms(start)
        step.update(outcome="FALLBACK" if error else "MISS", value=value, queries=len(queries))
        if not error:
            step["error"] = _cache_set(cache, keys.balance, value, ttl)
    truth = db_balance()
    step["db_value"] = truth
    step["stale"] = step["value"] != truth
    return step


# ---------------------------------------------------------------------------
# Status shown on the page
# ---------------------------------------------------------------------------

def connection_status(cache, keys):
    """A real round trip (SET then GET of a lab key with a short TTL). Never raises."""
    start = time.perf_counter()
    try:
        cache.set(keys.ping, "pong", PING_TTL)
        ok = cache.get(keys.ping) == "pong"
        return {"ok": ok, "ms": _ms(start), "error": None if ok else "UnexpectedReply"}
    except Exception as error:
        return {"ok": False, "ms": _ms(start), "error": _error_name(error)}


def expiration_status(cache, keys):
    """Is the branch report cached now, and for how many more seconds? (reads the payload only)"""
    try:
        payload = cache.get(keys.report)
    except Exception as error:
        return {"state": "unknown", "error": _error_name(error)}
    if payload is None:
        return {"state": "empty"}
    remaining = max(0, round(payload["expires_at"] - time.time()))
    return {"state": "cached", "remaining": remaining,
            "cached_at": datetime.fromtimestamp(payload["cached_at"], tz=dt_timezone.utc)}


def backend_description():
    cfg = settings.CACHES["default"]
    if cfg["BACKEND"].endswith("RedisCache"):
        db = str(cfg["LOCATION"]).rstrip("/").rsplit("/", 1)[-1]
        return {"kind": "Redis", "db": db if db.isdigit() else "0", "prefix": cfg.get("KEY_PREFIX", "")}
    return {"kind": "Local memory", "db": None, "prefix": cfg.get("KEY_PREFIX", "")}


# ---------------------------------------------------------------------------
# The lab actions. Each returns {"action", "title", "summary", "steps": [...], ...}.
# ---------------------------------------------------------------------------

def _report_step(label, result):
    return {"label": label, "outcome": result["outcome"], "value": result["value"], "db_value": result["value"],
            "redis_ms": result["redis_ms"], "pg_ms": result["pg_ms"], "queries": result["queries"],
            "error": result["error"], "stale": False}


def run_without_cache(cache, keys):
    result = read_report(cache, keys, use_cache=False)
    return {"title": "Run without cache", "steps": [_report_step("Branch report straight from PostgreSQL", result)],
            "summary": f"PostgreSQL ran the report query in {result['pg_ms']} ms ({result['queries']} database query). "
                       "The cache was not used.",
            "pg_ms": result["pg_ms"], "setup_ms": result["setup_ms"]}


def run_with_cache(cache, keys):
    result = read_report(cache, keys)
    if result["outcome"] == "HIT":
        summary = f"Cache HIT: Redis returned the stored report in {result['redis_ms']} ms with 0 database queries."
    elif result["outcome"] == "MISS":
        summary = (f"Cache MISS: the report was not cached, so PostgreSQL computed it in {result['pg_ms']} ms and "
                   f"it was stored for {lab_ttl()} s. Run it again to see a HIT.")
    else:
        summary = (f"Redis is unavailable ({result['error']}). PostgreSQL answered instead in {result['pg_ms']} ms. "
                   "The page keeps working without the cache.")
    return {"title": "Run with cache", "steps": [_report_step("Branch report, cache-aside", result)],
            "summary": summary, "pg_ms": result["pg_ms"], "redis_ms": result["redis_ms"], "setup_ms": result["setup_ms"]}


def compare(cache, keys):
    steps, pg_times, hit_times = [], [], []
    _cache_delete(cache, keys.report)                # start cold, so the first cached read is a real MISS
    for i in range(COMPARE_RUNS):
        r = read_report(cache, keys, use_cache=False)
        pg_times.append(r["pg_ms"])
        steps.append(_report_step(f"Without cache, run {i + 1}", r))
    first = read_report(cache, keys)
    steps.append(_report_step("With cache, first read", first))
    for i in range(COMPARE_RUNS):
        r = read_report(cache, keys)
        steps.append(_report_step(f"With cache, read {i + 2}", r))
        if r["outcome"] == "HIT":
            hit_times.append(r["redis_ms"])
    pg_median = round(statistics.median(pg_times), 3)
    out = {"title": "Compare performance", "steps": steps, "pg_ms": pg_median, "runs": COMPARE_RUNS}
    if hit_times:
        redis_median = round(statistics.median(hit_times), 3)
        speedup = round(pg_median / redis_median, 1) if redis_median > 0 else None
        out.update(redis_ms=redis_median, speedup=speedup,
                   summary=f"Median of {COMPARE_RUNS} runs each: PostgreSQL {pg_median} ms (1 query per run) vs "
                           f"Redis {redis_median} ms (0 queries per HIT): about {speedup}x faster on this computer.")
    else:
        out["summary"] = (f"Median PostgreSQL time {pg_median} ms. No cache HITs were possible "
                          f"({first['error'] or 'cache unavailable'}), so no speed improvement can be measured.")
    return out


def clear(cache, keys):
    deleted, error = 0, None
    for key in keys.all():
        removed, failed = _cache_delete(cache, key)
        deleted += removed
        error = error or failed
    summary = (f"Deleted {deleted} lab key(s) of yours. Nothing else in Redis was touched (no FLUSHDB)."
               if not error else f"Redis is unavailable ({error}); there was nothing to clear.")
    return {"title": "Clear lab cache", "steps": [], "summary": summary}


def expiration(cache, keys):
    prepare_demo_data()
    _cache_delete(cache, keys.balance)
    steps = [{"label": f"Read 1: stored with a {EXPIRY_DEMO_TTL} s TTL", **read_balance(cache, keys, EXPIRY_DEMO_TTL)},
             {"label": "Read 2: immediately after", **read_balance(cache, keys, EXPIRY_DEMO_TTL)}]
    time.sleep(EXPIRY_DEMO_WAIT)
    steps.append({"label": f"Read 3: after waiting {EXPIRY_DEMO_WAIT} s", **read_balance(cache, keys, EXPIRY_DEMO_TTL)})
    outcomes = [s["outcome"] for s in steps]
    ok = outcomes == ["MISS", "HIT", "MISS"]
    return {"title": "Test cache expiration", "steps": steps, "passed": ok,
            "summary": ("Redis deleted the key by itself when its TTL ran out: MISS, then HIT, then MISS again "
                        "after the wait." if ok else f"Unexpected sequence: {', '.join(outcomes)}.")}


def invalidation(cache, keys):
    prepare_demo_data()
    _cache_delete(cache, keys.balance)
    steps = [{"label": "Read: demo balance", **read_balance(cache, keys)},
             {"label": "Read again", **read_balance(cache, keys)}]
    with transaction.atomic():                      # update WITHOUT invalidating the cache
        _set_db_balance("1250.00")
    steps.append({"label": "Database updated to 1,250.00, cache NOT invalidated", **read_balance(cache, keys)})
    with transaction.atomic():                      # update and invalidate only after COMMIT
        _set_db_balance("1500.00")
        transaction.on_commit(lambda: _cache_delete(cache, keys.balance))
    steps.append({"label": "Database updated to 1,500.00, cache deleted after COMMIT", **read_balance(cache, keys)})
    stale, fresh = steps[2], steps[3]
    ok = stale["stale"] and not fresh["stale"] and fresh["outcome"] == "MISS"
    return {"title": "Test cache invalidation", "steps": steps, "passed": ok,
            "summary": ("Without invalidation the cache served stale data (1,000.00 while PostgreSQL held 1,250.00). "
                        "Deleting the key in transaction.on_commit() made the next read a MISS with the fresh value."
                        if ok else "Redis was unavailable, so every read came from PostgreSQL and nothing was stale.")}


class _ForcedRollback(Exception):
    pass


def rollback(cache, keys):
    prepare_demo_data()
    _cache_delete(cache, keys.balance)
    steps = [{"label": "Read: demo balance (cached)", **read_balance(cache, keys)}]
    try:
        with transaction.atomic():                  # correct: invalidate in on_commit
            _set_db_balance("9999.00")
            transaction.on_commit(lambda: _cache_delete(cache, keys.balance))
            raise _ForcedRollback
    except _ForcedRollback:
        pass
    steps.append({"label": "Update to 9,999.00 rolled back; invalidation was registered with on_commit()",
                  **read_balance(cache, keys)})
    try:
        with transaction.atomic():                  # wrong: write the cache INSIDE the transaction
            _set_db_balance("9999.00")
            _cache_set(cache, keys.balance, "9999.00", lab_ttl())
            raise _ForcedRollback
    except _ForcedRollback:
        pass
    steps.append({"label": "Wrong way: cache written inside the transaction, then rolled back", **read_balance(cache, keys)})
    _cache_delete(cache, keys.balance)              # repair the lab
    good, bad = steps[1], steps[2]
    ok = not good["stale"] and good["outcome"] == "HIT" and bad["stale"]
    return {"title": "Test transaction rollback", "steps": steps, "passed": ok,
            "summary": ("After the rollback, on_commit() never ran, so the cache kept the correct 1,000.00. Writing the "
                        "cache inside the transaction left a value (9,999.00) that never existed in PostgreSQL. "
                        "The lab key was deleted afterwards." if ok else
                        "Redis was unavailable, so the cache could not hold stale data in this run.")}


def failure(keys):
    prepare_demo_data()
    broken = RedisCache(UNREACHABLE_REDIS, {"OPTIONS": {"socket_connect_timeout": 0.3, "socket_timeout": 0.3}})
    try:
        step = {"label": "Cache-aside read while Redis is unreachable", **read_balance(broken, keys)}
    finally:
        broken.close()
    ok = step["outcome"] == "FALLBACK" and not step["stale"]
    return {"title": "Simulate Redis failure", "steps": [step], "passed": ok,
            "summary": (f"The cache read failed ({step['error']}) after {step['redis_ms']} ms. The lab fell back to "
                        f"PostgreSQL and still returned the correct value {step['value']}. The real Redis was not "
                        "stopped: this demo talks to an address where nothing listens."
                        if ok else "Unexpected result.")}


def run(action, user_id):
    keys = LabKeys(user_id)
    cache = lab_cache()
    handlers = {
        "without_cache": lambda: run_without_cache(cache, keys), "with_cache": lambda: run_with_cache(cache, keys),
        "compare": lambda: compare(cache, keys), "clear": lambda: clear(cache, keys),
        "expiration": lambda: expiration(cache, keys), "invalidation": lambda: invalidation(cache, keys),
        "rollback": lambda: rollback(cache, keys), "failure": lambda: failure(keys),
    }
    result = handlers[action]()
    result["action"] = action
    return result


# ---------------------------------------------------------------------------
# Per-staff statistics, kept in the Django session (works even when Redis is down)
# ---------------------------------------------------------------------------

def empty_stats():
    return {"hits": 0, "misses": 0, "fallbacks": 0, "pg_ms": None, "redis_ms": None, "speedup": None}


def update_stats(stats, result):
    for step in result.get("steps", []):
        if step["outcome"] == "HIT":
            stats["hits"] += 1
        elif step["outcome"] == "MISS":
            stats["misses"] += 1
        elif step["outcome"] == "FALLBACK":
            stats["fallbacks"] += 1
    if result.get("pg_ms") is not None:
        stats["pg_ms"] = result["pg_ms"]
    if result.get("redis_ms") is not None and result["action"] in ("with_cache", "compare"):
        hit = result["action"] == "compare" or result["steps"][0]["outcome"] == "HIT"
        if hit:
            stats["redis_ms"] = result["redis_ms"]
    if result["action"] == "compare":
        stats["speedup"] = result.get("speedup")
    return stats


def hit_rate(stats):
    total = stats["hits"] + stats["misses"]
    return round(100 * stats["hits"] / total, 1) if total else None
