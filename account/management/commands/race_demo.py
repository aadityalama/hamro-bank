"""
Classroom demo: race condition (lost update) and the fix with row locking.

Run with:  python manage.py race_demo

An ATM and a Mobile Banking app both withdraw 8000 from an account that has
10000, at the same moment. Only ONE should succeed.

  Scenario A - unsafe_withdraw() (no row lock):  BOTH succeed  -> bank loses 8000
  Scenario B - services.withdraw() (select_for_update): one succeeds, one is rejected

Two threads = two separate database connections = two separate transactions.
Both connections must see the account, so the demo really commits its own
temporary accounts (RACE-DEMO-...) and deletes exactly those at the end.
"""

import threading
import time
import uuid
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from account import services
from account.demo_isolation import isolated_demo_notifications
from account.models import Account, Transaction
from account.race_lab import run_in_parallel, run_second_waits_for_first, unsafe_withdraw

DEMO_PREFIX = "RACE-DEMO-"
START_BALANCE = Decimal("10000.00")
WITHDRAW_AMOUNT = Decimal("8000.00")


class Command(BaseCommand):
    help = "Compare unsafe (lost update) and safe (select_for_update) concurrent withdrawals."

    @isolated_demo_notifications("race_demo")
    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError(
                "This demo needs PostgreSQL (set DB_ENGINE=postgres in .env). "
                "SQLite has no row-level locks, so it cannot show this properly."
            )

        self.created_account_ids = []
        real_accounts_before = self.snapshot_real_accounts()
        other_records_before = self.snapshot_other_records()

        try:
            unsafe = self.scenario_a_unsafe()
            safe = self.scenario_b_safe()
            self.print_comparison(unsafe, safe)
        finally:
            self.title("Cleanup")
            self.stdout.write(f"Deleted this run's demo data: {self.delete_this_runs_data()}")
            self.stdout.write(f"ACC001 / ACC002 unchanged: {real_accounts_before == self.snapshot_real_accounts()}")
            self.stdout.write(f"Other transaction records unchanged: {other_records_before == self.snapshot_other_records()}")

    # ------------------------------------------------------------------
    # Scenario A: no row lock
    # ------------------------------------------------------------------

    def scenario_a_unsafe(self):
        account = self.create_demo_account("Unsafe")
        self.title("SCENARIO A - UNSAFE: read, check, write WITHOUT a row lock")
        self.stdout.write(f"Account {account.account_number}: {account.balance}. ATM and Mobile each withdraw {WITHDRAW_AMOUNT}.")

        # Both threads must read the balance before either may continue.
        # (Safe here: plain SELECTs take no lock, so nobody blocks anybody.)
        both_have_read = threading.Barrier(2, timeout=10)
        log = self.make_logger()

        def make_job():
            def after_read(balance_seen):
                log(threading.current_thread().name, f"read balance {balance_seen} (no lock) -> waits for the other")
                both_have_read.wait()
                log(threading.current_thread().name, f"checks {balance_seen} >= {WITHDRAW_AMOUNT}: {balance_seen >= WITHDRAW_AMOUNT}")

            def job():
                name = threading.current_thread().name
                log(name, "BEGIN")
                new_balance = unsafe_withdraw(account.id, WITHDRAW_AMOUNT, after_read=after_read)
                log(name, f"COMMIT, wrote balance {new_balance}")
                return new_balance

            return job

        results = run_in_parallel({"ATM": make_job(), "Mobile Banking": make_job()})
        return self.report(account, results)

    # ------------------------------------------------------------------
    # Scenario B: select_for_update()
    # ------------------------------------------------------------------

    def scenario_b_safe(self):
        account = self.create_demo_account("Safe")
        self.title("SCENARIO B - SAFE: services.withdraw() locks the row with select_for_update()")
        self.stdout.write(f"Account {account.account_number}: {account.balance}. ATM and Mobile each withdraw {WITHDRAW_AMOUNT}.")
        self.stdout.write("The ATM is paused while holding the lock, so we can SEE Mobile Banking waiting.")

        log = self.make_logger()

        def make_job(name):
            def job():
                log(name, "BEGIN; asks for the row lock (SELECT ... FOR UPDATE)")
                try:
                    new_balance = services.withdraw(account.id, WITHDRAW_AMOUNT)
                except services.InsufficientBalanceError as error:
                    log(name, f"REJECTED -> ROLLBACK, lock released ({error})")
                    raise
                log(name, f"COMMIT, wrote balance {new_balance}, lock released")
                return new_balance
            return job

        results = run_second_waits_for_first(
            first=("ATM", make_job("ATM")),
            second=("Mobile Banking", make_job("Mobile Banking")),
            on_event=log,
        )
        return self.report(account, results)

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------

    def report(self, account, results):
        self.stdout.write("")
        successes = 0
        for name in ("ATM", "Mobile Banking"):
            status, value = results[name]
            if status == "ok":
                successes += 1
                self.stdout.write(self.style.SUCCESS(f"  {name:<14} SUCCESS, balance after = {value}"))
            else:
                self.stdout.write(self.style.WARNING(f"  {name:<14} REJECTED: {type(value).__name__}: {value}"))

        account.refresh_from_db()
        records = list(Transaction.objects.filter(account=account).order_by("id"))
        total_withdrawn = sum((r.amount for r in records), Decimal("0.00"))
        discrepancy = (START_BALANCE - total_withdrawn) - account.balance

        self.stdout.write(f"  Successful withdrawals: {successes}   Total withdrawn: {total_withdrawn}   "
                          f"Final balance: {account.balance}")
        self.stdout.write(f"  Reconciliation: {START_BALANCE} - {total_withdrawn} = {START_BALANCE - total_withdrawn} "
                          f"vs balance {account.balance} -> discrepancy {discrepancy}")
        for r in records:
            self.stdout.write(f"  record #{r.id}: {r.transaction_type} {r.amount}, balance_after {r.balance_after}")

        return {
            "successes": successes,
            "rejected": 2 - successes,
            "withdrawn": total_withdrawn,
            "balance": account.balance,
            "records": len(records),
            "discrepancy": discrepancy,
        }

    def print_comparison(self, a, b):
        self.title("COMPARISON")
        rows = [
            ("Successful withdrawals", "successes"),
            ("Rejected withdrawals", "rejected"),
            ("Total withdrawn", "withdrawn"),
            ("Final balance", "balance"),
            ("Transaction records", "records"),
            ("Accounting discrepancy", "discrepancy"),
        ]
        self.stdout.write(f"  {'':<24}{'A: unsafe':>12}{'B: safe':>12}")
        for label, key in rows:
            self.stdout.write(f"  {label:<24}{str(a[key]):>12}{str(b[key]):>12}")

        self.stdout.write("""
  Why A failed: atomic() made each transaction all-or-nothing, but a plain
  SELECT takes no lock. Both read 10000, both passed the check, and the second
  UPDATE overwrote the first one (lost update).

  Why B works: select_for_update() locks the row INSIDE the atomic block,
  before the balance is read. Mobile Banking had to WAIT until the ATM
  committed, then it read the real balance (2000) and was correctly rejected.
  atomic() decides WHAT is undone; the row lock decides WHO waits.""")

    def make_logger(self):
        lock = threading.Lock()
        start = time.monotonic()

        def log(name, message):
            with lock:
                elapsed = (time.monotonic() - start) * 1000
                self.stdout.write(f"  [{elapsed:7.1f} ms] {name:<14} {message}")

        return log

    # ------------------------------------------------------------------
    # Demo data
    # ------------------------------------------------------------------

    def create_demo_account(self, label):
        account = Account.objects.create(
            account_number=DEMO_PREFIX + uuid.uuid4().hex[:6].upper(),
            name=f"Race Demo ({label})",
            balance=START_BALANCE,
        )
        self.created_account_ids.append(account.id)
        return account

    def delete_this_runs_data(self):
        """Delete ONLY the accounts this run created, and their records."""
        txn_count, _ = Transaction.objects.filter(account_id__in=self.created_account_ids).delete()
        acc_count, _ = Account.objects.filter(id__in=self.created_account_ids).delete()
        return f"{acc_count} account(s), {txn_count} transaction(s)"

    def snapshot_real_accounts(self):
        return list(
            Account.objects.filter(account_number__in=["ACC001", "ACC002"])
            .order_by("account_number")
            .values_list("account_number", "balance")
        )

    def snapshot_other_records(self):
        return list(
            Transaction.objects.exclude(account_id__in=self.created_account_ids)
            .order_by("id")
            .values_list("id", "account_id", "transaction_type", "amount", "balance_after")
        )

    def title(self, text):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(text))
