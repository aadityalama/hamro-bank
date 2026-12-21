"""
Classroom demo: Python read-modify-save vs Django F expressions.

Run with:  python manage.py f_expression_demo

Part A - 10 concurrent deposits of 1000, Python read-modify-save  -> lost updates
Part B - 10 concurrent deposits of 1000, F("balance") + 1000      -> 20000, nothing lost
Part C - 5 concurrent withdrawals of 3000, conditional F update    -> no overdraft
Part D - The SQL Django sends, and the "stale object" pitfall

The threads use separate database connections, so the demo really commits its
own temporary accounts (F-DEMO-...) and deletes exactly those at the end.
"""

import threading
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from account import services
from account.demo_isolation import isolated_demo_notifications
from account.f_expression_lab import f_deposit, f_withdraw, unsafe_python_deposit
from account.models import Account, IdempotencyRecord, Transaction
from account.race_lab import run_in_parallel

DEMO_PREFIX = "F-DEMO-"
START = Decimal("10000.00")
DEPOSIT = Decimal("1000.00")
DEPOSIT_COUNT = 10
WITHDRAW = Decimal("3000.00")
WITHDRAW_COUNT = 5


class Command(BaseCommand):
    help = "Compare Python read-modify-save with database-level F expression updates."

    @isolated_demo_notifications("f_expression_demo")
    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("This demo needs PostgreSQL (set DB_ENGINE=postgres in .env).")

        self.run_id = uuid.uuid4().hex[:6].upper()
        self.created_account_ids = []
        before = self.snapshot_protected_data()

        try:
            a = self.part_a_python_deposits()
            b = self.part_b_f_deposits()
            c = self.part_c_conditional_withdrawals()
            self.part_d_sql_and_pitfall()
            self.print_summary(a, b, c)
        finally:
            self.title("Cleanup")
            self.stdout.write(f"Deleted this run's demo data: {self.delete_this_runs_data()}")
            after = self.snapshot_protected_data()
            for label in before:
                self.stdout.write(f"{label} unchanged: {before[label] == after[label]}")

    # ------------------------------------------------------------------

    def part_a_python_deposits(self):
        account = self.create_account("A")
        self.title(f"PART A - Python read-modify-save: {DEPOSIT_COUNT} concurrent deposits of {DEPOSIT}")
        self.stdout.write(f"  {account.account_number} starts at {account.balance}. Expected: {START + DEPOSIT * DEPOSIT_COUNT}")
        self.stdout.write("  All deposits read the balance first (barrier), then each saves balance + 1000.")

        all_have_read = threading.Barrier(DEPOSIT_COUNT, timeout=15)  # plain SELECTs: nobody blocks
        jobs = {
            f"Deposit{i + 1}": (lambda: unsafe_python_deposit(account.id, DEPOSIT, after_read=lambda _: all_have_read.wait()))
            for i in range(DEPOSIT_COUNT)
        }
        results = run_in_parallel(jobs)
        return self.report_deposits(account, results)

    def part_b_f_deposits(self):
        account = self.create_account("B")
        self.title(f"PART B - F expression: {DEPOSIT_COUNT} concurrent deposits of {DEPOSIT}")
        self.stdout.write(f"  {account.account_number} starts at {account.balance}. Expected: {START + DEPOSIT * DEPOSIT_COUNT}")
        self.stdout.write("  All deposits start together (barrier BEFORE the update), each runs")
        self.stdout.write("  UPDATE ... SET balance = balance + 1000.")

        start_together = threading.Barrier(DEPOSIT_COUNT, timeout=15)

        def job():
            start_together.wait()
            return f_deposit(account.id, DEPOSIT)

        results = run_in_parallel({f"Deposit{i + 1}": job for i in range(DEPOSIT_COUNT)})
        return self.report_deposits(account, results)

    def part_c_conditional_withdrawals(self):
        account = self.create_account("C")
        self.title(f"PART C - Conditional F expression: {WITHDRAW_COUNT} concurrent withdrawals of {WITHDRAW}")
        self.stdout.write(f"  {account.account_number} starts at {account.balance}. Only 3 x {WITHDRAW} fit.")
        self.stdout.write("  Each runs UPDATE ... SET balance = balance - 3000 WHERE balance >= 3000.")

        start_together = threading.Barrier(WITHDRAW_COUNT, timeout=15)

        def job():
            start_together.wait()
            return f_withdraw(account.id, WITHDRAW)

        results = run_in_parallel({f"Withdraw{i + 1}": job for i in range(WITHDRAW_COUNT)})

        ok = sorted(value for status, value in results.values() if status == "ok")
        rejected = [value for status, value in results.values() if status == "error"]
        account.refresh_from_db()
        records = list(Transaction.objects.filter(account=account).order_by("id"))
        withdrawn = sum((r.amount for r in records), Decimal("0.00"))

        self.stdout.write(f"  Succeeded: {len(ok)} (balances returned: {', '.join(str(v) for v in ok)})")
        self.stdout.write(f"  Rejected : {len(rejected)}")
        for error in rejected:
            self.stdout.write(self.style.WARNING(f"    {type(error).__name__}: {error}"))
        self.stdout.write(f"  Final balance: {account.balance}   Total withdrawn: {withdrawn}   "
                          f"Records: {len(records)}   Discrepancy: {START - withdrawn - account.balance}")
        return {"ok": len(ok), "rejected": len(rejected), "balance": account.balance,
                "discrepancy": START - withdrawn - account.balance}

    def part_d_sql_and_pitfall(self):
        account = self.create_account("D")
        self.title("PART D - The SQL Django sends, and the stale-object pitfall")

        with CaptureQueriesContext(connection) as python_way:
            obj = Account.objects.get(pk=account.pk)
            obj.balance = obj.balance + DEPOSIT
            obj.save(update_fields=["balance"])
        with CaptureQueriesContext(connection) as f_way:
            Account.objects.filter(pk=account.pk).update(balance=F("balance") + DEPOSIT)

        update_sql = lambda queries: next(q["sql"] for q in queries if q["sql"].startswith("UPDATE"))
        self.stdout.write("  Python read-modify-save sends a FIXED number:")
        self.stdout.write(f"    {update_sql(python_way.captured_queries)}")
        self.stdout.write("  F expression sends ARITHMETIC that the database performs:")
        self.stdout.write(f"    {update_sql(f_way.captured_queries)}")

        self.stdout.write("")
        self.stdout.write("  Pitfall: the Python object does not know what the database did.")
        stale = Account.objects.get(pk=account.pk)
        self.stdout.write(f"    object loaded, balance in Python      : {stale.balance}")
        Account.objects.filter(pk=account.pk).update(balance=F("balance") + DEPOSIT)
        self.stdout.write(f"    after update(), balance in Python     : {stale.balance}   <- STALE")
        stale.refresh_from_db()
        self.stdout.write(f"    after refresh_from_db()               : {stale.balance}   <- real value")

        stale.balance = F("balance") + DEPOSIT
        stale.save(update_fields=["balance"])
        self.stdout.write(f"    obj.balance = F(...) + 1000; save()   : {stale.balance!r}")
        self.stdout.write("      (Django 6.x reads a field assigned an expression back after save().")
        self.stdout.write("       Older Django versions left an expression object here.)")
        self.stdout.write("  But queryset.update() never touches objects you already have,")
        self.stdout.write("  so the lab re-reads the account before writing balance_after.")

    # ------------------------------------------------------------------

    def report_deposits(self, account, results):
        errors = [value for status, value in results.values() if status == "error"]
        account.refresh_from_db()
        records = list(Transaction.objects.filter(account=account).order_by("id"))
        deposited = sum((r.amount for r in records), Decimal("0.00"))
        lost = START + deposited - account.balance
        balance_afters = [r.balance_after for r in records]

        self.stdout.write(f"  Successful deposits: {len(records)}   Errors: {len(errors)}")
        self.stdout.write(f"  Total deposited (records): {deposited}")
        self.stdout.write(f"  Final balance in DB      : {account.balance}")
        self.stdout.write(f"  balance_after values     : {', '.join(str(b) for b in balance_afters)}")
        if lost:
            self.stdout.write(self.style.ERROR(f"  LOST UPDATES: {lost} was deposited but is missing from the balance."))
        else:
            self.stdout.write(self.style.SUCCESS("  No lost updates: every deposit is in the balance."))
        return {"ok": len(records), "balance": account.balance, "lost": lost,
                "distinct_afters": len(set(balance_afters))}

    def print_summary(self, a, b, c):
        self.title("SUMMARY")
        self.stdout.write(f"  {'':<34}{'A: Python':>12}{'B: F expr':>12}")
        self.stdout.write(f"  {'Successful deposits':<34}{a['ok']:>12}{b['ok']:>12}")
        self.stdout.write(f"  {'Final balance (expected 20000.00)':<34}{str(a['balance']):>12}{str(b['balance']):>12}")
        self.stdout.write(f"  {'Lost money':<34}{str(a['lost']):>12}{str(b['lost']):>12}")
        self.stdout.write(f"  {'Distinct balance_after values':<34}{a['distinct_afters']:>12}{b['distinct_afters']:>12}")
        self.stdout.write(f"  Part C: {c['ok']} withdrawals succeeded, {c['rejected']} rejected, "
                          f"final balance {c['balance']}, discrepancy {c['discrepancy']}")
        self.stdout.write("""
  When F expressions are enough:
  - Simple arithmetic on ONE row: counters, deposits, "subtract if enough"
    (the condition goes in the same UPDATE ... WHERE).
  - Fast: one statement, no separate SELECT ... FOR UPDATE round trip.

  When select_for_update() is still needed:
  - The decision needs more than one simple condition (limits, fees, fraud
    rules, several fields) or you must show the balance to the user first.
  - Several rows must change together consistently (transfers between two
    accounts: lock both, in a fixed order).
  - You need to read, then write, based on what you read.
  Both protect against lost updates; services.py keeps using select_for_update()
  because transfers and the idempotency flow need the read-check-write pattern.""")

    # ------------------------------------------------------------------

    def create_account(self, label):
        account = Account.objects.create(
            account_number=f"{DEMO_PREFIX}{self.run_id}-{label}",
            name=f"F Expression Demo {label}",
            balance=START,
        )
        self.created_account_ids.append(account.id)
        return account

    def delete_this_runs_data(self):
        txn_count, _ = Transaction.objects.filter(account_id__in=self.created_account_ids).delete()
        acc_count, _ = Account.objects.filter(id__in=self.created_account_ids).delete()
        return f"{acc_count} account(s), {txn_count} transaction(s)"

    def snapshot_protected_data(self):
        user = get_user_model().objects.filter(username="Bankaccount").values(
            "pk", "password", "is_active", "is_staff", "is_superuser", "last_login").first()
        return {
            "ACC001 / ACC002": list(Account.objects.filter(account_number__in=["ACC001", "ACC002"])
                                    .order_by("account_number").values_list("account_number", "balance")),
            "Other transaction records": list(Transaction.objects.exclude(account_id__in=self.created_account_ids)
                                              .order_by("id").values_list("id", "account_id", "amount", "balance_after")),
            "Idempotency records": list(IdempotencyRecord.objects.order_by("id").values_list("id", "key", "response")),
            "Bankaccount superuser": user,  # compared, never printed
        }

    def title(self, text):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(text))
