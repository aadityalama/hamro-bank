"""
Celery Background Tasks & Scheduling Lab (Step 14F.2).

A classroom practical for background jobs. Everything here is ISOLATED from banking:

  * Tasks (account/tasks.py) work on synthetic data only: a simulated slow job, a demo PDF receipt
    with invented values, a simulated unreliable gateway, an idempotent "notice" counter and a check
    of a PostgreSQL transaction's status. No task reads or writes accounts, balances, transactions
    or idempotency records, and nothing sends real email or SMS.
  * Lab task tracking lives in Redis database 3 (next to Celery's results) under CELERY_LAB_PREFIX:
        <prefix>:task:<task id>     one hash per task sent by the lab (owner, label, state, times)
        <prefix>:u<user id>:...     that user's task list, duplicate guards and demo counters
        <prefix>:beat:...           scheduler heartbeat and the lab schedule switch
    Every key has a TTL (CELERY_LAB_TTL). "Clear" deletes only the current user's keys, the Celery
    results of that user's tasks, that user's offline-queue keys and generated files. Nothing here
    runs FLUSHDB or FLUSHALL.
  * Counts and states are never invented: they come from these records, which Celery's own worker
    signals update (task_prerun / task_postrun / task_revoked), and from Celery's result backend.
    Worker status is a real broadcast ping; scheduler status is the age of the last schedule that
    Beat actually sent.

Every time shown in the lab is measured with time.time() / time.perf_counter().
"""

import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timezone as dt_timezone
from pathlib import Path

import redis
from django.conf import settings
from django.db import connection, transaction

logger = logging.getLogger(__name__)

ACTIONS = ("sync", "async", "compare", "states", "receipt", "retry", "duplicate", "on_commit", "rollback",
           "beat_start", "beat_stop", "broker_down", "worker_down", "clear")

FINAL_STATES = ("SUCCESS", "FAILURE", "REVOKED", "NOT_QUEUED")
MAX_LISTED = 30                 # tasks shown in the lab (newest first)
MAX_TRACKED = 200               # older entries drop out of the user's list (their hashes expire by TTL)
WORKER_PING_TIMEOUT = 0.5       # seconds to wait for worker replies
STATE_COUNTDOWN = 4             # seconds the "PENDING" task of the states tour waits
STATE_SLOW_SECONDS = 3          # seconds the "STARTED" task of the states tour runs
RETRY_FAIL_TIMES = 3            # the retry demo fails three times, then succeeds
TXN_HOLD_SECONDS = 1.5          # how long the commit demo keeps its transaction open
OFFLINE_EXPIRES = 60            # seconds before a task in the unconsumed queue expires
BEAT_SWITCH_SECONDS = 600       # the lab schedule switches itself off after 10 minutes
UNREACHABLE_BROKER = "redis://127.0.0.1:1/2"   # port 1: nothing listens there (broker failure demo)
DEDUPE_NAMESPACE = uuid.UUID("6f1c0d3e-6a55-4b55-9d64-2f6b1c7a2e14")
TASK_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_clients = {}


# ---------------------------------------------------------------------------
# Redis access (results database) and key names
# ---------------------------------------------------------------------------

def store():
    """Redis client for the lab's tracking keys (CELERY_RESULT_BACKEND, database 3). Short timeouts."""
    url = settings.CELERY_RESULT_BACKEND
    client = _clients.get(url)
    if client is None:
        client = _clients[url] = redis.Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=2,
                                                      decode_responses=True)
    return client


def broker_client():
    url = settings.CELERY_BROKER_URL
    key = ("broker", url)
    client = _clients.get(key)
    if client is None:
        client = _clients[key] = redis.Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=2,
                                                      decode_responses=True)
    return client


def _prefix():
    return settings.CELERY_LAB_PREFIX


def task_key(task_id):
    return f"{_prefix()}:task:{task_id}"


def user_prefix(user_id):
    return f"{_prefix()}:u{int(user_id)}:"


def index_key(user_id):
    return user_prefix(user_id) + "tasks"


def beat_key(name):
    return f"{_prefix()}:beat:{name}"


def lab_queue():
    return settings.CELERY_LAB_QUEUE


def offline_queue(user_id):
    """A queue no worker listens to (the worker-unavailable demo). One per user, so Clear can delete it exactly."""
    return f"{lab_queue()}.offline.u{int(user_id)}"


def broker_queue_keys(queue):
    """The exact Redis keys kombu uses for one queue: its message list and its binding sets."""
    prefix = settings.CELERY_KEY_PREFIX
    return [f"{prefix}{queue}", f"{prefix}_kombu.binding.{queue}", f"{prefix}_kombu.binding_permanent.{queue}"]


def ttl():
    return int(settings.CELERY_LAB_TTL)


def _now():
    return time.time()


def _ms(start):
    return round((time.perf_counter() - start) * 1000, 3)


def _error_name(error):
    return type(error).__name__


def _iso(timestamp):
    if timestamp in (None, ""):
        return None
    return datetime.fromtimestamp(float(timestamp), tz=dt_timezone.utc).isoformat(timespec="milliseconds")


def celery_app():
    from bankpractice.celery import app
    return app


# ---------------------------------------------------------------------------
# Task tracking (written by the web process when a task is sent, updated by worker signals)
# ---------------------------------------------------------------------------

def create_record(owner_id, task_id, demo, label, task_name, state="PENDING", **extra):
    now = _now()
    fields = {"owner": int(owner_id), "demo": demo, "label": label, "task": task_name, "state": state,
              "queued_at": repr(now), "retries": 0, "attempts": "[]", "countdowns": "[]"}
    fields.update({k: v for k, v in extra.items() if v is not None})
    client = store()
    pipe = client.pipeline()
    pipe.hset(task_key(task_id), mapping=fields)
    pipe.expire(task_key(task_id), ttl())
    pipe.zadd(index_key(owner_id), {task_id: now})
    pipe.zremrangebyrank(index_key(owner_id), 0, -(MAX_TRACKED + 1))
    pipe.expire(index_key(owner_id), ttl())
    pipe.execute()
    return now


def _update_record(task_id, **fields):
    """Update a lab record only if it exists (tasks that were never sent by the lab are ignored)."""
    client = store()
    key = task_key(task_id)
    if not client.exists(key):
        return False
    client.hset(key, mapping={k: v for k, v in fields.items() if v is not None})
    return True


def mark_started(task_id, hostname=None):
    """task_prerun: one attempt starts (a retried task starts several times)."""
    client = store()
    key = task_key(task_id)
    record = client.hgetall(key)
    if not record:
        return False
    now = _now()
    attempts = json.loads(record.get("attempts") or "[]")
    attempts.append(round(now, 3))
    fields = {"state": "STARTED", "started_at": repr(now), "attempts": json.dumps(attempts)}
    if not record.get("first_started_at"):
        fields["first_started_at"] = repr(now)
    if hostname:
        fields["worker"] = hostname
    client.hset(key, mapping=fields)
    return True


def _short_text(value, limit=300):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def mark_finished(task_id, state, retval=None):
    """task_postrun: SUCCESS, FAILURE or RETRY, with the measured execution time of this attempt."""
    client = store()
    key = task_key(task_id)
    record = client.hgetall(key)
    if not record:
        return False
    now = _now()
    fields = {"state": state, "finished_at": repr(now)}
    if record.get("started_at"):
        fields["runtime_ms"] = round((now - float(record["started_at"])) * 1000, 3)
    if state == "RETRY":
        fields["retries"] = int(record.get("retries") or 0) + 1
        countdowns = json.loads(record.get("countdowns") or "[]")
        when = getattr(retval, "when", None)
        if isinstance(when, (int, float)):
            countdowns.append(when)
        fields["countdowns"] = json.dumps(countdowns)
        cause = getattr(retval, "exc", None)
        fields["retry_reason"] = _short_text(f"{_error_name(cause)}: {cause}" if cause else str(retval))
        fields.pop("finished_at")
    elif state == "FAILURE":
        fields["error"] = _short_text(f"{_error_name(retval)}: {retval}")
        fields["total_ms"] = round((now - float(record["queued_at"])) * 1000, 3)
    else:
        fields["result"] = _short_text(retval)
        fields["total_ms"] = round((now - float(record["queued_at"])) * 1000, 3)
        if isinstance(retval, dict) and retval.get("file"):
            fields["file"] = retval["file"]
    client.hset(key, mapping=fields)
    return True


def mark_revoked(task_id, expired=False):
    return _update_record(task_id, state="REVOKED", finished_at=repr(_now()),
                          error="Expired before a worker ran it" if expired else "Revoked")


def safe(function, *args, **kwargs):
    """Worker signal handlers call this: a tracking problem must never break a task."""
    try:
        return function(*args, **kwargs)
    except Exception as error:
        logger.warning("Celery lab: tracking update failed (%s).", _error_name(error))
        return None


# ---------------------------------------------------------------------------
# Sending tasks. dispatch() never raises: it reports the error instead.
# ---------------------------------------------------------------------------

def dispatch(task, owner_id, demo, label, args=(), task_id=None, queue=None, **options):
    """Record the task FIRST (so the worker's signals find it), then publish it to the broker."""
    task_id = task_id or str(uuid.uuid4())
    out = {"task_id": task_id, "label": label, "state": "PENDING", "dispatch_ms": None, "error": None}
    try:
        create_record(owner_id, task_id, demo, label, task.name, queue=queue or lab_queue())
    except redis.RedisError as error:
        out.update(state="NOT_QUEUED", error=f"Lab tracking unavailable ({_error_name(error)}); task not sent")
        return out
    start = time.perf_counter()
    try:
        task.apply_async(args=list(args), task_id=task_id, queue=queue or lab_queue(), **options)
        out["dispatch_ms"] = _ms(start)
    except Exception as error:     # broker down, timeout, ...
        out.update(dispatch_ms=_ms(start), state="NOT_QUEUED", error=_error_name(error))
        safe(_update_record, task_id, state="NOT_QUEUED", error=f"{_error_name(error)}: broker did not accept the task")
    return out


# ---------------------------------------------------------------------------
# Synthetic work shared by the synchronous demo and the Celery task
# ---------------------------------------------------------------------------

def slow_work(seconds):
    """The 'slow job': waits like a slow external service would (time.sleep), then returns a synthetic summary."""
    start = time.perf_counter()
    time.sleep(float(seconds))
    return {"job": "synthetic statement summary", "seconds": float(seconds), "work_ms": _ms(start)}


def _pdf_text(text):
    text = text.encode("ascii", "replace").decode("ascii")
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def receipt_pdf(lines, title="HAMRO BANK demo receipt"):
    """A minimal one-page PDF written by hand (no PDF library). lines: (font, size, text, y)."""
    ops = ["0.059 0.090 0.165 rg 0 762 595 80 re f",                # dark header band
           "0.231 0.510 0.965 rg 0 758 595 4 re f",                 # blue accent line
           "BT"]
    for font, size, text, y, light in lines:
        colour = "1 1 1 rg" if light else "0.059 0.090 0.165 rg"
        ops.append(f"{colour} /{font} {size} Tf 1 0 0 1 56 {y} Tm ({_pdf_text(text)}) Tj")
    ops.append("ET")
    ops.append("0.80 0.84 0.90 RG 0.8 w 56 120 m 539 120 l S")
    stream = "\n".join(ops).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Title (" + _pdf_text(title).encode("ascii") + b") /Producer (HAMRO BANK Celery Tasks Lab) >>",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 7 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def receipt_path(owner_id, task_id):
    if not TASK_ID_RE.match(str(task_id)):
        raise ValueError("not a lab task id")
    return Path(settings.CELERY_LAB_ARTIFACT_DIR) / f"u{int(owner_id)}" / f"{task_id}.pdf"


def write_receipt(owner_id, task_id, receipt_no, hostname):
    """Build and save the synthetic receipt. Returns {"file", "bytes"}."""
    generated = datetime.now(dt_timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    amount = 1000 + int(receipt_no[-4:]) % 9000 + 0.5
    lines = [
        ("F2", 22, "HAMRO BANK", 806, True),
        ("F1", 11, "Smart Banking Solutions", 784, True),
        ("F2", 16, "DEMO RECEIPT - SYNTHETIC DATA", 716, False),
        ("F1", 10, "Not a real transaction. Generated in the background by the Celery Tasks Lab.", 696, False),
        ("F1", 12, f"Receipt number:   {receipt_no}", 650, False),
        ("F1", 12, f"Generated (UTC):  {generated}", 628, False),
        ("F1", 12, "Account:          DEMO-0001 (synthetic, not a real account)", 606, False),
        ("F1", 12, "Customer:         Lab Student (synthetic)", 584, False),
        ("F1", 12, "Type:             Demo deposit receipt", 562, False),
        ("F2", 12, f"Amount:           NPR {amount:,.2f} (synthetic)", 540, False),
        ("F1", 10, f"Celery task: {task_id}", 498, False),
        ("F1", 10, f"Worker: {hostname or 'unknown'}", 482, False),
        ("F1", 9, "No money moved. PostgreSQL banking records were not read or changed.", 100, False),
        ("F1", 9, "HAMRO BANK - Banking Transaction & Concurrency Lab (classroom project).", 86, False),
    ]
    data = receipt_pdf(lines, title=f"HAMRO BANK demo receipt {receipt_no}")
    path = receipt_path(owner_id, task_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".part")
    temporary.write_bytes(data)
    os.replace(temporary, path)
    return {"file": path.name, "bytes": len(data), "receipt": receipt_no}


# ---------------------------------------------------------------------------
# Duplicate protection (idempotent task design)
# ---------------------------------------------------------------------------

_APPLY_ONCE = """
if redis.call('set', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then
  local count = redis.call('incr', KEYS[2])
  redis.call('expire', KEYS[2], ARGV[2])
  return {1, count}
end
return {0, tonumber(redis.call('get', KEYS[2]) or '0')}
"""


def apply_notice_once(owner_id, job_key, task_id):
    """Worker side: perform the synthetic side effect (a counter) at most once per job key, atomically."""
    base = user_prefix(owner_id)
    applied, count = store().eval(_APPLY_ONCE, 2, f"{base}done:{job_key}", f"{base}effect:{job_key}", task_id, ttl())
    return {"applied": bool(applied), "effect_count": int(count),
            "note": "side effect applied" if applied else "duplicate ignored: this job was already done"}


# ---------------------------------------------------------------------------
# Scheduler (Celery Beat)
# ---------------------------------------------------------------------------

def record_beat_sent():
    """Called in the Beat process each time it sends the lab task (before_task_publish)."""
    store().set(beat_key("last_sent"), repr(_now()), ex=ttl())


def scheduled_tick(task_id, hostname=None):
    """Body of the scheduled task (runs on the worker). Records a tick only while the lab schedule is ON."""
    client = store()
    client.set(beat_key("last_run"), repr(_now()), ex=ttl())
    owner = client.get(beat_key("enabled"))
    if not owner:
        return {"recorded": False, "reason": "lab schedule is off"}
    owner = int(owner)
    create_record(owner, task_id, "beat", "Scheduled by Celery Beat", "account.tasks.lab_scheduled_tick",
                  state="STARTED", started_at=repr(_now()), worker=hostname)
    count = client.incr(user_prefix(owner) + "beat_ticks")
    client.expire(user_prefix(owner) + "beat_ticks", ttl())
    return {"recorded": True, "tick": count}


def scheduler_status(user_id=None):
    interval = float(settings.CELERY_LAB_BEAT_SECONDS)
    out = {"interval": interval, "running": False, "last_sent_age": None, "last_run_age": None,
           "enabled_for": None, "enabled_ttl": None, "ticks": 0, "error": None}
    try:
        client = store()
        pipe = client.pipeline()
        pipe.get(beat_key("last_sent"))
        pipe.get(beat_key("last_run"))
        pipe.get(beat_key("enabled"))
        pipe.ttl(beat_key("enabled"))
        pipe.get(user_prefix(user_id or 0) + "beat_ticks")
        last_sent, last_run, enabled, enabled_ttl, ticks = pipe.execute()
    except redis.RedisError as error:
        out["error"] = _error_name(error)
        return out
    now = _now()
    if last_sent:
        out["last_sent_age"] = round(now - float(last_sent), 1)
        out["running"] = out["last_sent_age"] <= interval * 2 + 5
    if last_run:
        out["last_run_age"] = round(now - float(last_run), 1)
    if enabled:
        out["enabled_for"] = "you" if user_id and int(enabled) == int(user_id) else "another superuser"
        out["enabled_ttl"] = enabled_ttl if enabled_ttl and enabled_ttl > 0 else None
    out["ticks"] = int(ticks or 0)
    return out


# ---------------------------------------------------------------------------
# Status shown on the page and by the JSON endpoint
# ---------------------------------------------------------------------------

def _redis_db(url):
    return (str(url).rstrip("/").rsplit("/", 1)[-1] or "0")


def broker_status():
    out = {"ok": False, "ms": None, "db": _redis_db(settings.CELERY_BROKER_URL), "prefix": settings.CELERY_KEY_PREFIX,
           "queue": lab_queue(), "waiting": None, "error": None}
    start = time.perf_counter()
    try:
        client = broker_client()
        client.ping()
        out["ms"] = _ms(start)
        out["waiting"] = client.llen(broker_queue_keys(lab_queue())[0])
        out["ok"] = True
    except redis.RedisError as error:
        out.update(ms=_ms(start), error=_error_name(error))
    return out


def results_status():
    out = {"ok": False, "ms": None, "db": _redis_db(settings.CELERY_RESULT_BACKEND), "error": None}
    start = time.perf_counter()
    try:
        store().ping()
        out.update(ok=True, ms=_ms(start))
    except redis.RedisError as error:
        out.update(ms=_ms(start), error=_error_name(error))
    return out


def worker_status(timeout=WORKER_PING_TIMEOUT):
    """A real broadcast ping. Only workers that answer within the timeout are counted."""
    start = time.perf_counter()
    try:
        replies = celery_app().control.inspect(timeout=timeout).ping() or {}
    except Exception as error:
        return {"online": 0, "names": [], "ms": _ms(start), "error": _error_name(error)}
    names = sorted(name for name, reply in replies.items() if isinstance(reply, dict) and reply.get("ok") == "pong")
    return {"online": len(names), "names": names, "ms": _ms(start), "error": None}


def _backend_state(task_id):
    try:
        return celery_app().AsyncResult(task_id).state
    except Exception:
        return None


def _backend_outcome(task_id, state):
    """Celery stores a task's result BEFORE task_postrun updates the lab record. In that short gap, read the
    result (or error) from Celery's own result backend instead of showing an empty one."""
    try:
        value = celery_app().AsyncResult(task_id).result
    except Exception:
        return None, None
    if state == "FAILURE":
        return None, _short_text(f"{_error_name(value)}: {value}") if value is not None else None
    return (result_text(json.dumps(value, default=str)) if value is not None else None), None


def _download_url(owner_id, task_id, record):
    if not record.get("file"):
        return None
    try:
        if not receipt_path(owner_id, task_id).is_file():
            return None
    except ValueError:
        return None
    from django.urls import reverse
    return reverse("bank:celery_lab_receipt", args=[task_id])


def task_rows(user_id, limit=MAX_LISTED):
    client = store()
    ids = client.zrevrange(index_key(user_id), 0, limit - 1)
    pipe = client.pipeline()
    for task_id in ids:
        pipe.hgetall(task_key(task_id))
    rows = []
    for task_id, record in zip(ids, pipe.execute()):
        if not record or int(record.get("owner", -1)) != int(user_id):
            continue
        state = record.get("state", "PENDING")
        backend_state = None
        if state not in FINAL_STATES:                          # cross-check with Celery's result backend
            backend_state = _backend_state(task_id)
            if backend_state and backend_state != "PENDING":
                state = backend_state
        result, error = result_text(record.get("result")), record.get("error")
        if backend_state in ("SUCCESS", "FAILURE") and not result and not error:
            result, error = _backend_outcome(task_id, backend_state)
        rows.append({
            "id": task_id, "short": task_id[:8], "label": record.get("label", ""), "demo": record.get("demo", ""),
            "task": record.get("task", "").rsplit(".", 1)[-1], "state": state, "backend_state": backend_state,
            "retries": int(record.get("retries") or 0), "countdowns": json.loads(record.get("countdowns") or "[]"),
            "attempts": len(json.loads(record.get("attempts") or "[]")),
            "queued_at": _iso(record.get("queued_at")), "runtime_ms": _float(record.get("runtime_ms")),
            "total_ms": _float(record.get("total_ms")), "result": result, "error": error,
            "retry_reason": record.get("retry_reason"),
            "worker": record.get("worker"), "download": _download_url(user_id, task_id, record),
        })
    return rows


def _float(value):
    return None if value in (None, "") else float(value)


HIDDEN_RESULT_FIELDS = {"checked_at", "file", "work_ms"}


def result_text(raw):
    """A task's JSON result as short readable text, e.g. 'transaction: committed'."""
    if not raw:
        return ""
    try:
        value = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(value, dict):
        return " · ".join(f"{k.replace('_', ' ')}: {v}" for k, v in value.items() if k not in HIDDEN_RESULT_FIELDS)
    return str(value)


def count_states(rows):
    counts = {"pending": 0, "running": 0, "succeeded": 0, "failed": 0, "retry_waiting": 0, "retries": 0,
              "retried_tasks": 0, "revoked": 0, "not_queued": 0, "total": len(rows)}
    names = {"PENDING": "pending", "STARTED": "running", "SUCCESS": "succeeded", "FAILURE": "failed",
             "RETRY": "retry_waiting", "REVOKED": "revoked", "NOT_QUEUED": "not_queued"}
    for row in rows:
        if row["state"] in names:
            counts[names[row["state"]]] += 1
        counts["retries"] += row["retries"]
        counts["retried_tasks"] += 1 if row["retries"] else 0
    return counts


def snapshot(user_id, with_worker=True):
    """Everything the lab page shows, measured now. Never raises."""
    out = {"generated_at": _iso(_now()), "broker": broker_status(), "results": results_status(),
           "worker": worker_status() if with_worker else None, "scheduler": scheduler_status(user_id),
           "tasks": [], "tracking_error": None}
    try:
        out["tasks"] = task_rows(user_id)
    except redis.RedisError as error:
        out["tracking_error"] = _error_name(error)
    out["counts"] = count_states(out["tasks"])
    finished = [row for row in out["tasks"] if row["runtime_ms"] is not None and row["state"] in ("SUCCESS", "FAILURE")]
    out["last_execution"] = ({"ms": finished[0]["runtime_ms"], "label": finished[0]["label"], "state": finished[0]["state"]}
                             if finished else None)
    return out


# ---------------------------------------------------------------------------
# The lab actions. Each returns {"title", "summary", "steps": [...], ...}.
# A step: {"label", "task_id", "state", "dispatch_ms", "request_ms", "note", "error"}.
# ---------------------------------------------------------------------------

def _task_step(sent, note=""):
    return {"label": sent["label"], "task_id": sent["task_id"], "state": sent["state"],
            "dispatch_ms": sent["dispatch_ms"], "error": sent["error"], "note": note}


def _not_sent(results):
    return [r for r in results if r["state"] == "NOT_QUEUED"]


def _broker_note(results):
    failed = _not_sent(results)
    return f" {len(failed)} task(s) could not be sent ({failed[0]['error']})." if failed else ""


def demo_sync(owner_id):
    start = time.perf_counter()
    result = slow_work(settings.CELERY_LAB_SLOW_SECONDS)
    request_ms = _ms(start)
    step = {"label": "Slow job run inside the web request", "task_id": None, "state": "DONE IN REQUEST",
            "dispatch_ms": None, "request_ms": request_ms, "exec_ms": result["work_ms"], "total_ms": request_ms,
            "error": None, "note": "The browser waited for the whole job."}
    return {"title": "Run slow task synchronously", "steps": [step], "sync_request_ms": request_ms,
            "summary": f"The page waited {request_ms} ms: the slow job ({settings.CELERY_LAB_SLOW_SECONDS:g} s of "
                       "simulated work) ran inside the request, so nothing came back until it finished."}


def demo_async(owner_id):
    from . import tasks
    sent = dispatch(tasks.lab_slow_job, owner_id, "async", "Slow job sent to Celery",
                    args=[settings.CELERY_LAB_SLOW_SECONDS])
    out = {"title": "Run slow task asynchronously", "steps": [_task_step(sent, "The worker runs it; watch the state change.")],
           "async_request_ms": sent["dispatch_ms"], "async_task_id": sent["task_id"]}
    if sent["state"] == "NOT_QUEUED":
        out["summary"] = f"The broker did not accept the task ({sent['error']}). Nothing was queued."
        out["passed"] = False
    else:
        out["summary"] = (f"Celery queued the job in {sent['dispatch_ms']} ms and the page returned at once. A worker "
                          "runs the slow part in the background: its execution and total completion time appear "
                          "below when it finishes.")
    return out


def demo_compare(owner_id):
    sync = demo_sync(owner_id)
    async_ = demo_async(owner_id)
    steps = sync["steps"] + async_["steps"]
    out = {"title": "Compare synchronous and asynchronous", "steps": steps,
           "sync_request_ms": sync["sync_request_ms"], "async_request_ms": async_["async_request_ms"],
           "async_task_id": async_["async_task_id"]}
    if async_["async_request_ms"] and async_["steps"][0]["state"] != "NOT_QUEUED":
        faster = round(sync["sync_request_ms"] / async_["async_request_ms"], 1) if async_["async_request_ms"] > 0 else None
        out["speedup"] = faster
        out["summary"] = (f"Request response time: synchronous {sync['sync_request_ms']} ms vs asynchronous "
                          f"{async_['async_request_ms']} ms (the page came back about {faster}x sooner). The total "
                          "completion time of the Celery job is still about as long as the work itself: Celery moves "
                          "the waiting to a worker, it does not remove it.")
    else:
        out.update(summary=async_["summary"], passed=False)
    return out


def demo_states(owner_id):
    from . import tasks
    sent = [
        dispatch(tasks.lab_slow_job, owner_id, "states", f"Waits {STATE_COUNTDOWN} s before it may start (PENDING)",
                 args=[0.2], countdown=STATE_COUNTDOWN),
        dispatch(tasks.lab_slow_job, owner_id, "states", f"Runs for {STATE_SLOW_SECONDS} s (STARTED)",
                 args=[STATE_SLOW_SECONDS]),
        dispatch(tasks.lab_unreliable_gateway, owner_id, "states", "Fails once, retried automatically (RETRY)",
                 args=[1]),
        dispatch(tasks.lab_always_fails, owner_id, "states", "Always raises an error (FAILURE)"),
    ]
    return {"title": "Task states", "steps": [_task_step(s) for s in sent], "passed": False if _not_sent(sent) else None,
            "summary": "Four tasks were sent. Watch them move through PENDING, STARTED, RETRY, SUCCESS and FAILURE "
                       "in the table below (updated every few seconds)." + _broker_note(sent)}


def demo_receipt(owner_id):
    from . import tasks
    receipt_no = f"LAB-{uuid.uuid4().int % 1_000_000:06d}"
    sent = dispatch(tasks.lab_generate_receipt, owner_id, "receipt", f"Demo PDF receipt {receipt_no}",
                    args=[owner_id, receipt_no])
    return {"title": "Generate PDF receipt", "steps": [_task_step(sent, "A download link appears when the worker finishes.")],
            "summary": ("A worker is building a one-page PDF with synthetic data only. When it succeeds, the "
                        "download link appears below; only you can download it." if sent["state"] != "NOT_QUEUED"
                        else f"The broker did not accept the task ({sent['error']})."),
            "passed": False if sent["state"] == "NOT_QUEUED" else None}


def demo_retry(owner_id):
    from . import tasks
    sent = dispatch(tasks.lab_unreliable_gateway, owner_id, "retry",
                    f"Simulated gateway fails {RETRY_FAIL_TIMES} times, then succeeds", args=[RETRY_FAIL_TIMES])
    policy = tasks.RETRY_POLICY
    delays = [min(policy["retry_backoff_max"], policy["retry_backoff"] * 2 ** n) for n in range(RETRY_FAIL_TIMES)]
    return {"title": "Automatic retry with exponential backoff", "steps": [_task_step(sent)],
            "summary": (f"The task raises a temporary error on its first {RETRY_FAIL_TIMES} attempts. Celery retries it "
                        f"automatically after {', '.join(f'{d:g}' for d in delays)} s (doubling, capped at "
                        f"{policy['retry_backoff_max']} s, at most {policy['max_retries']} retries). The table records "
                        "every countdown the worker actually used." if sent["state"] != "NOT_QUEUED"
                        else f"The broker did not accept the task ({sent['error']})."),
            "passed": False if sent["state"] == "NOT_QUEUED" else None}


def demo_duplicate(owner_id):
    from . import tasks
    job_key = f"notice-{uuid.uuid4().hex[:12]}"
    job_task_id = str(uuid.uuid5(DEDUPE_NAMESPACE, f"u{int(owner_id)}:{job_key}"))
    guard = user_prefix(owner_id) + f"dedupe:{job_key}"
    steps, sent_all = [], []
    for attempt in (1, 2, 3):
        start = time.perf_counter()
        try:
            claimed = store().set(guard, job_task_id, nx=True, ex=ttl())
        except redis.RedisError as error:
            steps.append({"label": f"Request {attempt}: send the notice job", "task_id": None, "state": "NOT_QUEUED",
                          "dispatch_ms": _ms(start), "error": _error_name(error), "note": "Guard unavailable"})
            continue
        if claimed:
            sent = dispatch(tasks.lab_idempotent_notice, owner_id, "duplicate",
                            f"Request {attempt}: notice job (first request wins)", args=[owner_id, job_key],
                            task_id=job_task_id)
            sent_all.append(sent)
            steps.append(_task_step(sent, "Guard claimed with Redis SET NX; same job id every time."))
        else:
            steps.append({"label": f"Request {attempt}: same notice job again", "task_id": None, "state": "SKIPPED",
                          "dispatch_ms": _ms(start), "error": None,
                          "note": f"Already queued as task {job_task_id[:8]}: not sent again."})
    redelivery = dispatch(tasks.lab_idempotent_notice, owner_id, "duplicate",
                          "Simulated redelivery of the same job (at-least-once delivery)", args=[owner_id, job_key])
    sent_all.append(redelivery)
    steps.append(_task_step(redelivery, "Bypasses the send guard on purpose; the task itself must ignore it."))
    return {"title": "Duplicate protection", "steps": steps, "passed": False if _not_sent(sent_all) else None,
            "summary": "Three identical requests produced one task: the deterministic task id and the SET NX guard "
                       "stopped requests 2 and 3. A fourth copy was then delivered anyway, as a broker may do after "
                       "a crash: the task checks its own done-marker, so the side effect runs once (effect count 1)."
                       + _broker_note(sent_all)}


def current_xid():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_current_xact_id()::text")
        return cursor.fetchone()[0]


class _ForcedRollback(Exception):
    pass


def demo_on_commit(owner_id):
    from . import tasks
    holder = {}
    with transaction.atomic():
        xid = current_xid()
        transaction.on_commit(lambda: holder.update(sent=dispatch(
            tasks.lab_check_commit, owner_id, "on_commit", "Sent with transaction.on_commit() (right)", args=[xid])),
            robust=True)
        time.sleep(TXN_HOLD_SECONDS)                 # the transaction is still open: nothing has been sent yet
        sent_before_commit = "sent" in holder
    right = holder.get("sent")
    with transaction.atomic():
        xid_wrong = current_xid()
        wrong = dispatch(tasks.lab_check_commit, owner_id, "on_commit", "Sent INSIDE the transaction (wrong)",
                         args=[xid_wrong])
        time.sleep(TXN_HOLD_SECONDS)                 # the worker can run before this COMMIT
    steps = [
        {"label": f"Transaction open for {TXN_HOLD_SECONDS:g} s with an on_commit() callback registered", "task_id": None,
         "state": "SENT" if sent_before_commit else "NOT SENT YET", "dispatch_ms": None, "error": None,
         "note": "on_commit() waits for COMMIT."},
        _task_step(right, "The worker checks the transaction: expect 'committed'.") if right else
        {"label": "on_commit() callback", "task_id": None, "state": "NOT_QUEUED", "dispatch_ms": None,
         "error": "callback did not run", "note": ""},
        _task_step(wrong, "Ran while the transaction was still open: expect 'in progress'."),
    ]
    sent = [s for s in (right, wrong) if s]
    return {"title": "Dispatch after commit", "steps": steps,
            "passed": False if sent_before_commit or not right or _not_sent(sent) else None,
            "summary": "Each task asks PostgreSQL for the status of the transaction that sent it. The on_commit() task "
                       "can only start after COMMIT, so it sees 'committed'. The task sent inside the transaction "
                       f"started while it was still open ({TXN_HOLD_SECONDS:g} s): it would have looked for data that "
                       "was not saved yet." + _broker_note(sent)}


def demo_rollback(owner_id):
    from . import tasks
    holder = {}
    try:
        with transaction.atomic():
            xid = current_xid()
            transaction.on_commit(lambda: holder.update(sent=dispatch(
                tasks.lab_check_commit, owner_id, "rollback", "on_commit() task", args=[xid])), robust=True)
            raise _ForcedRollback
    except _ForcedRollback:
        pass
    try:
        with transaction.atomic():
            xid_wrong = current_xid()
            wrong = dispatch(tasks.lab_check_commit, owner_id, "rollback",
                             "Sent INSIDE the transaction, which then rolled back (wrong)", args=[xid_wrong], countdown=1)
            raise _ForcedRollback
    except _ForcedRollback:
        pass
    steps = [
        {"label": "Transaction rolled back; an on_commit() callback was registered", "task_id": None,
         "state": "SENT" if holder else "NOT SENT", "dispatch_ms": None, "error": None,
         "note": "Correct: on_commit() callbacks are discarded on rollback, so no task exists."},
        _task_step(wrong, "Runs 1 s later and finds the transaction 'aborted': a job for a change that never happened."),
    ]
    return {"title": "Rolled-back transaction does not dispatch", "steps": steps,
            "passed": False if holder or wrong["state"] == "NOT_QUEUED" else None,
            "summary": ("After the rollback the on_commit() callback never ran: no task was sent. The task sent "
                        "inside the transaction was already in the queue, and it will run for a change that "
                        "PostgreSQL threw away." if not holder else "Unexpected: the on_commit() callback ran.")
                       + _broker_note([wrong])}


def demo_beat_start(owner_id):
    client = store()
    current = client.get(beat_key("enabled"))
    if current and int(current) != int(owner_id):
        return {"title": "Start scheduled task", "steps": [], "passed": False,
                "summary": "Another superuser has switched the lab schedule on. It switches off by itself within "
                           f"{BEAT_SWITCH_SECONDS // 60} minutes."}
    client.set(beat_key("enabled"), int(owner_id), ex=BEAT_SWITCH_SECONDS)
    status = scheduler_status(owner_id)
    interval = settings.CELERY_LAB_BEAT_SECONDS
    if status["running"]:
        detail = f"Beat is running (last schedule sent {status['last_sent_age']} s ago)."
    else:
        detail = ("Beat has not sent a schedule recently, so no ticks will appear until it is started: "
                  "myenv/bin/celery -A bankpractice beat --loglevel=info")
    return {"title": "Start scheduled task", "steps": [], "passed": None if status["running"] else False,
            "summary": f"Lab schedule ON for {BEAT_SWITCH_SECONDS // 60} minutes. Every {interval:g} s Celery Beat "
                       f"sends a task; a worker runs it and records a tick in your task list. {detail}"}


def demo_beat_stop(owner_id):
    client = store()
    current = client.get(beat_key("enabled"))
    if current and int(current) == int(owner_id):
        client.delete(beat_key("enabled"))
        summary = "Lab schedule OFF. Beat keeps sending its task, but the task now records nothing."
    elif current:
        summary = "The lab schedule was switched on by another superuser, so it was left on."
    else:
        summary = "The lab schedule was already off."
    return {"title": "Stop scheduled task", "steps": [], "summary": summary}


def _unreachable_app():
    from celery import Celery
    broken = Celery("hamro-bank-broker-down-demo", set_as_current=False)
    broken.conf.update(
        broker_url=UNREACHABLE_BROKER, broker_connection_timeout=0.3, broker_connection_retry=False,
        broker_connection_max_retries=0, task_publish_retry=False, task_serializer="json", accept_content=["json"],
        broker_transport_options={"socket_connect_timeout": 0.3, "socket_timeout": 0.3, "max_retries": 0},
    )
    return broken


def demo_broker_down(owner_id):
    """A committed change plus a broker that cannot be reached. The real Redis keeps running."""
    from . import tasks
    task_id = str(uuid.uuid4())
    label = "Notification for the committed demo change (broker unreachable)"
    holder = {}

    def send_notification():
        start = time.perf_counter()
        broken = _unreachable_app()
        try:
            broken.send_task(tasks.lab_slow_job.name, args=[0.1], task_id=task_id, queue=lab_queue(), retry=False)
            holder.update(ok=True, ms=_ms(start))
        except Exception as error:     # kombu OperationalError: connection refused
            holder.update(ok=False, ms=_ms(start), error=_error_name(error))
        finally:
            broken.close()

    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE IF NOT EXISTS celery_lab_demo_change (id serial PRIMARY KEY, note text NOT NULL)")
    committed, row_id, saved = False, None, False
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO pg_temp.celery_lab_demo_change (note) VALUES (%s) RETURNING id",
                               ["synthetic demo change"])
                row_id = cursor.fetchone()[0]
            transaction.on_commit(send_notification, robust=True)
        committed = True
    finally:
        if row_id is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_temp.celery_lab_demo_change WHERE id = %s", [row_id])
                saved = cursor.fetchone()[0] == 1
    try:
        create_record(owner_id, task_id, "broker_down", label, tasks.lab_slow_job.name,
                      state="SUCCESS" if holder.get("ok") else "NOT_QUEUED",
                      error=None if holder.get("ok") else f"{holder.get('error')}: broker unreachable, task lost")
    except redis.RedisError:
        pass
    steps = [
        {"label": "Demo change saved in a PostgreSQL transaction (temporary table)", "task_id": None,
         "state": "COMMITTED" if committed and saved else "NOT SAVED", "dispatch_ms": None, "error": None,
         "note": "The row is in PostgreSQL after COMMIT."},
        {"label": label, "task_id": task_id, "state": "SENT" if holder.get("ok") else "NOT_QUEUED",
         "dispatch_ms": holder.get("ms"), "error": holder.get("error"),
         "note": "Sent from on_commit(); the failure is caught, not raised."},
    ]
    ok = committed and saved and holder.get("ok") is False
    return {"title": "Simulate broker unavailability", "steps": steps, "passed": ok,
            "summary": (f"The transaction COMMITTED and its row is saved. Sending the follow-up task then failed "
                        f"({holder.get('error')} after {holder.get('ms')} ms), and the page reports exactly that: the "
                        "change is not shown as failed. But the task is lost. A transactional outbox fixes this: save "
                        "the job in an outbox table in the SAME transaction, and let a relay send it to Celery later. "
                        "The real Redis was not stopped: this demo sends to a port where nothing listens."
                        if ok else "Unexpected result: see the steps.")}


def demo_worker_down(owner_id):
    from . import tasks
    queue = offline_queue(owner_id)
    sent = dispatch(tasks.lab_slow_job, owner_id, "worker_down", "Sent to a queue no worker listens to",
                    args=[0.1], queue=queue, expires=OFFLINE_EXPIRES)
    waiting = None
    if sent["state"] != "NOT_QUEUED":
        try:
            waiting = broker_client().llen(broker_queue_keys(queue)[0])
        except redis.RedisError:
            pass
    step = _task_step(sent, f"Messages waiting in that queue: {waiting if waiting is not None else 'unknown'}.")
    return {"title": "Simulate worker unavailability", "steps": [step],
            "passed": False if sent["state"] == "NOT_QUEUED" else None,
            "summary": ("The broker accepted the task, but no worker consumes this queue, so it stays PENDING. "
                        "Celery cannot tell 'waiting' from 'unknown task': PENDING only means no worker has reported "
                        f"on it. The task expires after {OFFLINE_EXPIRES} s, so a worker started later discards it "
                        "instead of running a stale job. The real worker was not stopped."
                        if sent["state"] != "NOT_QUEUED" else f"The broker did not accept the task ({sent['error']}).")}


def clear(owner_id):
    """Delete ONLY this user's lab records, their Celery results, offline-queue keys and generated files."""
    deleted = {"records": 0, "results": 0, "keys": 0, "queue_keys": 0, "files": 0}
    error = None
    try:
        client = store()
        ids = client.zrange(index_key(owner_id), 0, -1)
        app = celery_app()
        for task_id in ids:
            deleted["records"] += client.delete(task_key(task_id))
            try:
                app.AsyncResult(task_id).forget()       # deletes exactly this task's result key
                deleted["results"] += 1
            except Exception:
                pass
        keys = list(client.scan_iter(match=user_prefix(owner_id) + "*", count=200))
        deleted["keys"] = client.delete(*keys) if keys else 0
        if client.get(beat_key("enabled")) == str(int(owner_id)):
            client.delete(beat_key("enabled"))
        deleted["queue_keys"] = broker_client().delete(*broker_queue_keys(offline_queue(owner_id)))
    except redis.RedisError as err:
        error = _error_name(err)
    folder = Path(settings.CELERY_LAB_ARTIFACT_DIR) / f"u{int(owner_id)}"
    if folder.is_dir():
        deleted["files"] = sum(1 for item in folder.iterdir() if item.is_file())
        shutil.rmtree(folder)
    summary = (f"Deleted {deleted['records']} task record(s), {deleted['results']} Celery result(s), "
               f"{deleted['keys']} other lab key(s) of yours, {deleted['queue_keys']} offline-queue key(s) and "
               f"{deleted['files']} generated file(s). Other users' tasks and all other Redis data were not touched "
               "(no FLUSHDB).")
    if error:
        summary = f"Redis is unavailable ({error}); generated files were removed ({deleted['files']}), records were not."
    return {"title": "Clear lab history", "steps": [], "summary": summary, "deleted": deleted,
            "passed": False if error else None}


HANDLERS = {
    "sync": demo_sync, "async": demo_async, "compare": demo_compare, "states": demo_states,
    "receipt": demo_receipt, "retry": demo_retry, "duplicate": demo_duplicate, "on_commit": demo_on_commit,
    "rollback": demo_rollback, "beat_start": demo_beat_start, "beat_stop": demo_beat_stop,
    "broker_down": demo_broker_down, "worker_down": demo_worker_down, "clear": clear,
}


def run(action, owner_id):
    start = time.perf_counter()
    try:
        result = HANDLERS[action](owner_id)
    except redis.RedisError as error:
        result = {"title": action.replace("_", " ").capitalize(), "steps": [], "passed": False,
                  "summary": f"Redis is unavailable ({_error_name(error)}); the demo could not run."}
    result["action"] = action
    result["request_ms"] = _ms(start)
    return result


# ---------------------------------------------------------------------------
# Per-user measurements kept in the Django session
# ---------------------------------------------------------------------------

def empty_stats():
    return {"last_request_ms": None, "last_action": None, "sync_request_ms": None, "async_request_ms": None,
            "async_task_id": None, "speedup": None}


def update_stats(stats, result):
    stats["last_request_ms"] = result["request_ms"]
    stats["last_action"] = result["title"]
    for name in ("sync_request_ms", "async_request_ms", "async_task_id"):
        if result.get(name) is not None:
            stats[name] = result[name]
    if result.get("speedup") is not None:
        stats["speedup"] = result["speedup"]
    elif stats["sync_request_ms"] and stats["async_request_ms"]:
        stats["speedup"] = round(stats["sync_request_ms"] / stats["async_request_ms"], 1)
    return stats
