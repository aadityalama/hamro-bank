"""
Celery tasks for the Celery Tasks Lab (Step 14F.2). Synthetic data only.

None of these tasks touches banking data: no Account, Transaction or IdempotencyRecord is read or
written, no money moves, and nothing sends real email or SMS. Deposits, withdrawals, transfers and
balance updates stay in account/services.py (PostgreSQL transactions, row locks, idempotency).

The worker signal handlers at the bottom keep the lab's task records honest: they update a record
only when Celery really starts, finishes, retries or revokes that task.
"""

import time

from celery import shared_task, signals
from django.db import connection

from . import celery_lab as lab

LAB_TASK_PREFIX = "account.tasks.lab_"

# Bounded exponential backoff for the retry demo: countdown = min(retry_backoff_max, retry_backoff * 2**n).
RETRY_POLICY = {"retry_backoff": 1, "retry_backoff_max": 4, "max_retries": 4}


class TransientGatewayError(Exception):
    """A simulated temporary outage of an external service (safe to retry)."""


class SimulatedTaskError(Exception):
    """A simulated permanent error (not retried)."""


@shared_task(name="account.tasks.lab_slow_job")
def lab_slow_job(seconds):
    """The same slow job the synchronous demo runs inside the request."""
    return lab.slow_work(seconds)


@shared_task(name="account.tasks.lab_always_fails")
def lab_always_fails():
    raise SimulatedTaskError("Simulated failure: the synthetic statement could not be built")


@shared_task(bind=True, name="account.tasks.lab_unreliable_gateway", autoretry_for=(TransientGatewayError,),
             retry_jitter=False, **RETRY_POLICY)
def lab_unreliable_gateway(self, fail_times):
    """Fails on its first `fail_times` attempts with a temporary error; Celery retries it automatically."""
    attempt = self.request.retries + 1
    if self.request.retries < int(fail_times):
        raise TransientGatewayError(f"Simulated gateway timeout on attempt {attempt}")
    return {"attempts": attempt, "note": f"succeeded on attempt {attempt}"}


@shared_task(bind=True, name="account.tasks.lab_generate_receipt")
def lab_generate_receipt(self, owner_id, receipt_no):
    """Builds a one-page demo PDF receipt (synthetic values) in CELERY_LAB_ARTIFACT_DIR/u<owner>/."""
    return lab.write_receipt(owner_id, self.request.id, receipt_no, self.request.hostname)


@shared_task(bind=True, name="account.tasks.lab_idempotent_notice")
def lab_idempotent_notice(self, owner_id, job_key):
    """Idempotent: the synthetic side effect (a counter) happens at most once per job key."""
    return lab.apply_notice_once(owner_id, job_key, self.request.id)


@shared_task(name="account.tasks.lab_check_commit")
def lab_check_commit(xid):
    """Asks PostgreSQL for the status of the transaction that sent this task: committed, in progress or aborted."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_xact_status(%s::xid8)", [str(xid)])
        status = cursor.fetchone()[0]
    return {"transaction": status, "checked_at": round(time.time(), 3)}


@shared_task(bind=True, name="account.tasks.lab_scheduled_tick")
def lab_scheduled_tick(self):
    """Sent by Celery Beat every CELERY_LAB_BEAT_SECONDS. Records a tick only while the lab schedule is on."""
    return lab.scheduled_tick(self.request.id, self.request.hostname)


# ---------------------------------------------------------------------------
# Signals: update the lab's records from what Celery actually does.
# ---------------------------------------------------------------------------

def _is_lab_task(task):
    return getattr(task, "name", "").startswith(LAB_TASK_PREFIX)


@signals.task_prerun.connect
def _lab_task_started(task_id=None, task=None, **kwargs):
    if _is_lab_task(task):
        lab.safe(lab.mark_started, task_id, getattr(task.request, "hostname", None))


@signals.task_postrun.connect
def _lab_task_finished(task_id=None, task=None, retval=None, state=None, **kwargs):
    if _is_lab_task(task) and state:
        lab.safe(lab.mark_finished, task_id, state, retval)


@signals.task_revoked.connect
def _lab_task_revoked(request=None, expired=False, **kwargs):
    if request is not None and str(getattr(request, "name", "") or getattr(request, "task", "")).startswith(LAB_TASK_PREFIX):
        lab.safe(lab.mark_revoked, request.id, expired)


@signals.before_task_publish.connect
def _lab_beat_sent(sender=None, **kwargs):
    # Only Celery Beat sends the scheduled tick, so this is a heartbeat from the scheduler process itself.
    if sender == "account.tasks.lab_scheduled_tick":
        lab.safe(lab.record_beat_sent)
