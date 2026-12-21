"""
Classroom demo of transaction.atomic() and rollback.

Run with:  python manage.py atomic_demo

It works on two temporary accounts (DEMO-A and DEMO-B). Everything the demo
creates is rolled back at the end, so ACC001 and ACC002 are never touched and
nothing is left behind in the database.
"""

from decimal import Decimal
from unittest import mock

from django.core.management.base import BaseCommand
from django.db import transaction

from account import services
from account.demo_isolation import isolated_demo_notifications
from account.models import Account, Transaction


class Command(BaseCommand):
    help = "Show deposit, withdrawal, transfer and a rolled-back failed transfer."

    @isolated_demo_notifications("atomic_demo")
    def handle(self, *args, **options):
        before = self.snapshot_real_accounts()

        # Outer block: holds all demo data so we can throw it away at the end.
        with transaction.atomic():
            self.run_demo()
            transaction.set_rollback(True)  # undo everything the demo created

        self.title("Cleanup check")
        left_over = Account.objects.filter(account_number__startswith="DEMO-").count()
        self.stdout.write(f"Demo accounts left in the database: {left_over}")
        unchanged = before == self.snapshot_real_accounts()
        self.stdout.write(f"ACC001 / ACC002 unchanged: {unchanged}")

    # ------------------------------------------------------------------

    def run_demo(self):
        a = Account.objects.create(account_number="DEMO-A", name="Demo Sender", balance=Decimal("1000.00"))
        b = Account.objects.create(account_number="DEMO-B", name="Demo Receiver", balance=Decimal("500.00"))

        self.title("1. Initial balances")
        self.show_balances(a, b)

        self.title("2. Deposit 200.00 into DEMO-A")
        services.deposit(a.id, Decimal("200.00"))
        self.show_balances(a, b)

        self.title("3. Withdraw 150.00 from DEMO-B")
        services.withdraw(b.id, Decimal("150.00"))
        self.show_balances(a, b)

        self.title("4. Transfer 300.00 from DEMO-A to DEMO-B")
        services.transfer(a.id, b.id, Decimal("300.00"))
        self.show_balances(a, b)

        self.title("5a. Transfer 5000.00 from DEMO-A (insufficient balance)")
        try:
            services.transfer(a.id, b.id, Decimal("5000.00"))
        except services.InsufficientBalanceError as error:
            self.stdout.write(self.style.WARNING(f"Rejected: {error}"))
        self.show_balances(a, b)

        self.title("5b. Transfer 400.00 that crashes AFTER the sender is debited")
        records_before = Transaction.objects.count()
        self.stdout.write("We make the 2nd Account.save() call (the receiver) raise an error.")
        self.stdout.write("This fake crash lives only in this demo, not in services.py.")

        real_save = Account.save
        save_calls = {"count": 0}

        def save_that_crashes_for_receiver(account, *args, **kwargs):
            save_calls["count"] += 1
            if save_calls["count"] == 2:
                raise RuntimeError("Simulated crash before the receiver is saved")
            real_save(account, *args, **kwargs)
            sender_now = Account.objects.get(pk=account.pk).balance
            self.stdout.write(f"  Inside atomic(): sender saved, balance in DB is now {sender_now}")

        with mock.patch.object(Account, "save", autospec=True, side_effect=save_that_crashes_for_receiver):
            try:
                services.transfer(a.id, b.id, Decimal("400.00"))
            except RuntimeError as error:
                self.stdout.write(self.style.ERROR(f"  Transfer failed: {error}"))

        self.stdout.write("After the failure, atomic() rolled the transfer back:")
        self.show_balances(a, b)
        new_records = Transaction.objects.count() - records_before
        self.stdout.write(f"New transaction records from the failed transfer: {new_records}")

        self.title("6. Final balances")
        self.show_balances(a, b)
        a.refresh_from_db()
        b.refresh_from_db()
        self.stdout.write(f"Total money: {a.balance + b.balance}  "
                          f"(1500.00 start + 200.00 deposit - 150.00 withdrawal = 1550.00)")

        self.title("7. Transaction records")
        for txn in Transaction.objects.filter(account__in=[a, b]).order_by("id"):
            self.stdout.write(
                f"  #{txn.id:<3} {txn.account.account_number:<7} {txn.transaction_type:<13} "
                f"amount={txn.amount:>8}  balance_after={txn.balance_after:>8}"
            )

        self.title("Rolling back all demo data")

    # ------------------------------------------------------------------

    def show_balances(self, *accounts):
        for account in accounts:
            account.refresh_from_db()  # always read the real value from the database
            self.stdout.write(f"  {account.account_number}: {account.balance}")

    def snapshot_real_accounts(self):
        return list(
            Account.objects.filter(account_number__in=["ACC001", "ACC002"])
            .order_by("account_number")
            .values_list("account_number", "balance")
        )

    def title(self, text):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(text))
