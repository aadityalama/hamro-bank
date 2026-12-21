"""
Classroom demo: duplicate payment prevention with idempotency keys.

Run with:  python manage.py idempotency_demo

Part 1 - Retry:       the same transfer is sent twice with the same key.
Part 2 - Conflict:    the same key is reused with a different amount.
Part 3 - Double-click: two identical requests with the same key arrive at the
                       SAME time from two connections.

The demo creates its own temporary accounts (IDEM-DEMO-...) and keys, really
commits them (the threads in Part 3 need to see them), and deletes exactly
those at the end.
"""

import threading
import time
import uuid
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from account import services
from account.demo_isolation import isolated_demo_notifications
from account.models import Account, IdempotencyRecord, Transaction
from account.race_lab import run_second_waits_for_first

DEMO_PREFIX = "IDEM-DEMO-"
SENDER_START = Decimal("10000.00")
RECEIVER_START = Decimal("5000.00")
AMOUNT = Decimal("3000.00")


class Command(BaseCommand):
    help = "Show that the same idempotency key moves money only once."

    @isolated_demo_notifications("idempotency_demo")
    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("This demo needs PostgreSQL (set DB_ENGINE=postgres in .env).")

        self.run_id = uuid.uuid4().hex[:6].upper()
        self.created_account_ids = []
        self.used_keys = []
        real_before = self.snapshot_real_accounts()
        other_txns_before = self.snapshot_other_transactions()
        other_keys_before = self.snapshot_other_keys()

        try:
            self.part_1_and_2()
            self.part_3_double_click()
        finally:
            self.title("Cleanup")
            self.stdout.write(f"Deleted this run's demo data: {self.delete_this_runs_data()}")
            self.stdout.write(f"ACC001 / ACC002 unchanged: {real_before == self.snapshot_real_accounts()}")
            self.stdout.write(f"Other transaction records unchanged: {other_txns_before == self.snapshot_other_transactions()}")
            self.stdout.write(f"Other idempotency records unchanged: {other_keys_before == self.snapshot_other_keys()}")

    # ------------------------------------------------------------------

    def part_1_and_2(self):
        sender, receiver = self.create_pair("1")
        key = self.new_key("transfer")

        self.title("PART 1 - Network retry: the same request is sent twice")
        self.show_balances("Initial", sender, receiver)
        self.stdout.write(f"  Idempotency key: {key}")

        result_1 = services.transfer(sender.id, receiver.id, AMOUNT, idempotency_key=key)
        self.stdout.write(f"  Request #1  transfer {AMOUNT} -> returned {self.fmt(result_1)}   (money moved)")
        self.show_balances("After #1", sender, receiver)

        self.stdout.write("  ... the client never saw the answer (timeout) and retries with the SAME key ...")
        result_2 = services.transfer(sender.id, receiver.id, AMOUNT, idempotency_key=key)
        self.stdout.write(f"  Request #2  transfer {AMOUNT} -> returned {self.fmt(result_2)}   (stored result, no money moved)")
        self.show_balances("After #2", sender, receiver)
        self.stdout.write(f"  Same answer both times: {result_1 == result_2}")

        self.title("PART 2 - Same key reused with a DIFFERENT amount")
        try:
            services.transfer(sender.id, receiver.id, Decimal("2500.00"), idempotency_key=key)
        except services.IdempotencyConflictError as error:
            self.stdout.write(self.style.WARNING(f"  Rejected: {error}"))
        self.show_balances("After conflict", sender, receiver)

        self.title("Result for Part 1 + 2")
        self.report(sender, receiver, key)

    def part_3_double_click(self):
        sender, receiver = self.create_pair("3")
        key = self.new_key("double-click")

        self.title("PART 3 - Double-click: two identical requests at the SAME time")
        self.show_balances("Initial", sender, receiver)
        self.stdout.write(f"  Idempotency key: {key}")
        self.stdout.write("  Click 1 is paused after it has claimed the key and locked the accounts,")
        self.stdout.write("  so we can watch Click 2 wait on the UNIQUE key instead of paying twice.")

        log = self.make_logger()

        def make_job(name):
            def job():
                log(name, "BEGIN; INSERT idempotency key ...")
                result = services.transfer(sender.id, receiver.id, AMOUNT, idempotency_key=key)
                log(name, f"done, returned {self.fmt(result)}")
                return result
            return job

        results = run_second_waits_for_first(
            first=("Click 1", make_job("Click 1")),
            second=("Click 2", make_job("Click 2")),
            hold_after_locks=2,  # a transfer locks two accounts
            on_event=log,
        )
        self.stdout.write("")
        for name in ("Click 1", "Click 2"):
            status, value = results[name]
            self.stdout.write(f"  {name}: {status.upper()} {self.fmt(value) if status == 'ok' else value}")

        self.title("Result for Part 3")
        self.report(sender, receiver, key)

    # ------------------------------------------------------------------

    def report(self, sender, receiver, key):
        sender.refresh_from_db()
        receiver.refresh_from_db()
        record = IdempotencyRecord.objects.get(key=key)
        txns = list(Transaction.objects.filter(account__in=[sender, receiver]).order_by("id"))

        moved_out = sum((t.amount for t in txns if t.transaction_type == Transaction.TRANSFER_OUT), Decimal("0.00"))
        moved_in = sum((t.amount for t in txns if t.transaction_type == Transaction.TRANSFER_IN), Decimal("0.00"))
        discrepancy = (SENDER_START + RECEIVER_START) - (sender.balance + receiver.balance)
        sender_check = SENDER_START - moved_out - sender.balance
        receiver_check = RECEIVER_START + moved_in - receiver.balance

        self.stdout.write(f"  Sender balance   : {sender.balance}  (expected 7000.00)")
        self.stdout.write(f"  Receiver balance : {receiver.balance}  (expected 8000.00)")
        self.stdout.write(f"  Logical transfers (idempotency records for this key): "
                          f"{IdempotencyRecord.objects.filter(key=key).count()}")
        self.stdout.write(f"  Transaction records: {len(txns)}")
        for t in txns:
            self.stdout.write(f"    #{t.id:<4} {t.account.account_number:<17} {t.transaction_type:<12} "
                              f"amount={t.amount}  balance_after={t.balance_after}  key={t.idempotency_record.key}")
        self.stdout.write(f"  Stored response  : {record.response}")
        self.stdout.write(f"  Money in system  : {SENDER_START + RECEIVER_START} before, "
                          f"{sender.balance + receiver.balance} after -> discrepancy {discrepancy}")
        self.stdout.write(f"  Per-account reconciliation differences: sender {sender_check}, receiver {receiver_check}")

    # ------------------------------------------------------------------

    def create_pair(self, label):
        sender = Account.objects.create(account_number=f"{DEMO_PREFIX}{self.run_id}-S{label}",
                                        name=f"Idempotency Demo Sender {label}", balance=SENDER_START)
        receiver = Account.objects.create(account_number=f"{DEMO_PREFIX}{self.run_id}-R{label}",
                                          name=f"Idempotency Demo Receiver {label}", balance=RECEIVER_START)
        self.created_account_ids += [sender.id, receiver.id]
        return sender, receiver

    def new_key(self, label):
        key = f"demo-{label}-{uuid.uuid4()}"
        self.used_keys.append(key)
        return key

    def delete_this_runs_data(self):
        """Delete ONLY this run's records, keys and accounts (in that order, because of PROTECT)."""
        txn_count, _ = Transaction.objects.filter(account_id__in=self.created_account_ids).delete()
        key_count, _ = IdempotencyRecord.objects.filter(key__in=self.used_keys).delete()
        acc_count, _ = Account.objects.filter(id__in=self.created_account_ids).delete()
        return f"{acc_count} account(s), {txn_count} transaction(s), {key_count} idempotency record(s)"

    def snapshot_real_accounts(self):
        return list(Account.objects.filter(account_number__in=["ACC001", "ACC002"])
                    .order_by("account_number").values_list("account_number", "balance"))

    def snapshot_other_transactions(self):
        return list(Transaction.objects.exclude(account_id__in=self.created_account_ids)
                    .order_by("id").values_list("id", "account_id", "transaction_type", "amount", "balance_after"))

    def snapshot_other_keys(self):
        return list(IdempotencyRecord.objects.exclude(key__in=self.used_keys)
                    .order_by("id").values_list("id", "key", "response"))

    def show_balances(self, label, sender, receiver):
        sender.refresh_from_db()
        receiver.refresh_from_db()
        self.stdout.write(f"  {label:<15} sender {sender.balance:>9} | receiver {receiver.balance:>9}")

    def fmt(self, result):
        return f"(sender {result[0]}, receiver {result[1]})"

    def make_logger(self):
        lock = threading.Lock()
        start = time.monotonic()

        def log(name, message):
            with lock:
                self.stdout.write(f"  [{(time.monotonic() - start) * 1000:7.1f} ms] {name:<8} {message}")

        return log

    def title(self, text):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(text))
