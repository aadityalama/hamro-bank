"""
Race condition lab helpers (Steps 7 and 8).

WARNING: unsafe_withdraw() is DELIBERATELY UNSAFE. It exists only to show the
"lost update" problem in class. Never use it for real money. The real,
safe version is services.withdraw(), which locks the row first (Step 8).

Why transaction.atomic() does not save us here
----------------------------------------------
atomic() gives "all or nothing" for ONE transaction. It does not stop TWO
transactions from reading the same balance at the same time:

    ATM     : BEGIN; SELECT balance -> 10000
    Mobile  : BEGIN; SELECT balance -> 10000      (plain SELECT takes no lock)
    ATM     : 10000 >= 8000, OK. UPDATE balance = 2000; COMMIT
    Mobile  : 10000 >= 8000, OK (it still believes 10000!)
              UPDATE balance = 2000; COMMIT       (overwrites ATM's update)

Both withdrawals "succeed", 16000 leaves an account that only had 10000, and
the balance still says 2000. Each transaction was atomic; the problem is that
the balance check used a value that was already out of date.

The fix: select_for_update() (Step 8)
-------------------------------------
    ATM     : BEGIN; SELECT ... FOR UPDATE -> 10000  (ATM now holds the row lock)
    Mobile  : BEGIN; SELECT ... FOR UPDATE           (must WAIT for ATM's lock)
    ATM     : 10000 >= 8000, OK. UPDATE balance = 2000; COMMIT (lock released)
    Mobile  : ... gets the lock, reads the NEW balance -> 2000
              2000 >= 8000? No -> rejected, ROLLBACK
"""

import threading
import time
from collections import defaultdict
from unittest import mock

from django.db import connection, transaction

from . import services
from .models import Account, Transaction
from .services import InsufficientBalanceError, validate_amount


def unsafe_withdraw(account_id, amount, after_read=None):
    """
    Withdraw money WITHOUT locking the row (read -> check -> write).

    after_read: optional function called right after the balance is read.
    The demo and tests use it to pause both threads at exactly the same
    point, so the race happens every time instead of only "sometimes".
    """
    amount = validate_amount(amount)

    with transaction.atomic():
        # Plain SELECT: no row lock, other transactions can read the same row.
        account = Account.objects.get(pk=account_id)
        balance_seen = account.balance

        if after_read is not None:
            after_read(balance_seen)

        if balance_seen < amount:
            raise InsufficientBalanceError(
                f"Insufficient balance: saw {balance_seen}, tried to withdraw {amount}."
            )

        # The new balance is calculated in Python from the (possibly stale) value we read.
        account.balance = balance_seen - amount
        account.save(update_fields=["balance"])

        Transaction.objects.create(
            account=account,
            transaction_type=Transaction.WITHDRAWAL,
            amount=amount,
            balance_after=account.balance,
        )

    return account.balance


def start_job(name, func, results):
    """
    Run func() in a new thread named `name` and store its outcome in results[name]:
    ("ok", return_value) or ("error", exception).

    Django gives every thread its OWN database connection, so each job runs
    in its own, separate database transaction - just like two real users.
    """
    def runner():
        try:
            results[name] = ("ok", func())
        except Exception as error:
            results[name] = ("error", error)
        finally:
            connection.close()  # close this thread's own database connection

    thread = threading.Thread(target=runner, name=name)
    thread.start()
    return thread


def join_jobs(threads, timeout=30):
    for thread in threads:
        thread.join(timeout)
        if thread.is_alive():
            raise RuntimeError(f"Thread {thread.name} did not finish within {timeout} seconds.")


def run_in_parallel(jobs, timeout=30):
    """
    Run each job in its own thread at the same time and return the results.

    jobs: {"name": function_with_no_arguments}
    Returns {"name": ("ok", return_value)} or {"name": ("error", exception)}.
    """
    results = {}
    threads = [start_job(name, func, results) for name, func in jobs.items()]
    join_jobs(threads, timeout)
    return results


# ---------------------------------------------------------------------------
# Step 8: watching one transaction wait for another one's row lock
# ---------------------------------------------------------------------------

def current_backend_pid():
    """The PostgreSQL process id of this thread's database connection."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def wait_until_waiting_for_lock(backend_pid, timeout=10):
    """
    Ask PostgreSQL (pg_stat_activity) until the given connection is blocked
    waiting for a lock. Returns (wait_event_type, wait_event), e.g. ("Lock", "transactionid").
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid = %s",
                [backend_pid],
            )
            row = cursor.fetchone()
        if row and row[0] == "Lock":
            return row
        time.sleep(0.01)
    raise TimeoutError(f"Connection {backend_pid} never started waiting for a lock.")


def run_second_waits_for_first(first, second, hold_after_locks=1, on_event=None, while_second_waits=None, timeout=10):
    """
    A controlled, repeatable way to watch row locking in action.

    first, second: (name, function) pairs that call the real services.

    1. Start `first`. Pause it right after it has locked `hold_after_locks`
       rows with select_for_update(). It KEEPS those locks while paused.
    2. Start `second`. Wait until PostgreSQL itself reports that `second`
       is blocked, waiting for a lock.
    3. Optionally call while_second_waits() (tests use it to inspect the locks).
    4. Let `first` continue and commit. That releases its locks, so `second`
       gets the lock and reads the fresh, committed data.

    Only `first` ever pauses, and only while `second` is NOT holding any lock
    it needs, so this can never deadlock. (A two-thread barrier AFTER taking
    the same lock would: the second thread could never reach the barrier.)

    The pause is added from outside by temporarily wrapping
    services.get_locked_account - services.py itself has no test hooks.
    """
    first_name, first_func = first
    second_name, second_func = second
    say = on_event or (lambda name, message: None)

    first_has_locks = threading.Event()
    let_first_continue = threading.Event()
    second_pid_ready = threading.Event()
    second_pid = {}
    lock_counts = defaultdict(int)
    real_get_locked_account = services.get_locked_account

    def get_locked_account_and_maybe_pause(account_id):
        account = real_get_locked_account(account_id)  # blocks if another transaction holds this lock
        name = threading.current_thread().name
        lock_counts[name] += 1
        say(name, f"LOCKED {account.account_number}, reads balance {account.balance}")
        if name == first_name and lock_counts[name] == hold_after_locks:
            first_has_locks.set()
            say(name, "pauses while HOLDING the lock")
            let_first_continue.wait(timeout)
            say(name, "continues")
        return account

    def second_job():
        second_pid["pid"] = current_backend_pid()
        second_pid_ready.set()
        return second_func()

    results = {}
    threads = []
    with mock.patch.object(services, "get_locked_account", side_effect=get_locked_account_and_maybe_pause):
        try:
            threads.append(start_job(first_name, first_func, results))
            if not first_has_locks.wait(timeout):
                raise RuntimeError(f"{first_name} never acquired its lock.")

            threads.append(start_job(second_name, second_job, results))
            if not second_pid_ready.wait(timeout):
                raise RuntimeError(f"{second_name} never started.")

            wait_type, wait_event = wait_until_waiting_for_lock(second_pid["pid"], timeout)
            say(second_name, f"is WAITING for the lock (pg_stat_activity: {wait_type}/{wait_event})")
            if while_second_waits is not None:
                while_second_waits()
        finally:
            let_first_continue.set()  # never leave the first thread paused
            join_jobs(threads, timeout)
    return results
