from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase

from .models import Account, Transaction


class AccountModelTests(TestCase):
    def test_create_account_and_str(self):
        account = Account.objects.create(account_number="T001", name="Alice", balance=Decimal("100.00"))
        self.assertEqual(account.balance, Decimal("100.00"))
        self.assertEqual(str(account), "T001 - Alice (Balance: 100.00)")

    def test_default_balance_is_zero(self):
        account = Account.objects.create(account_number="T002", name="Bob")
        self.assertEqual(account.balance, Decimal("0.00"))

    def test_account_number_must_be_unique(self):
        Account.objects.create(account_number="T003", name="Carol")
        with self.assertRaises(IntegrityError):
            Account.objects.create(account_number="T003", name="Someone Else")

    def test_negative_balance_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            Account.objects.create(account_number="T004", name="Dave", balance=Decimal("-1.00"))

    def test_update_to_negative_balance_rejected_by_database(self):
        account = Account.objects.create(account_number="T005", name="Eve", balance=Decimal("50.00"))
        with self.assertRaises(IntegrityError):
            Account.objects.filter(pk=account.pk).update(balance=Decimal("-10.00"))


class TransactionModelTests(TestCase):
    def setUp(self):
        self.account = Account.objects.create(account_number="T100", name="Frank", balance=Decimal("500.00"))

    def test_create_transaction_and_str(self):
        txn = Transaction.objects.create(
            account=self.account,
            transaction_type=Transaction.DEPOSIT,
            amount=Decimal("200.00"),
            balance_after=Decimal("700.00"),
        )
        self.assertEqual(str(txn), "DEPOSIT of 200.00 on T100")
        self.assertEqual(self.account.transactions.count(), 1)

    def test_zero_amount_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            Transaction.objects.create(
                account=self.account,
                transaction_type=Transaction.DEPOSIT,
                amount=Decimal("0.00"),
                balance_after=Decimal("500.00"),
            )

    def test_negative_amount_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            Transaction.objects.create(
                account=self.account,
                transaction_type=Transaction.WITHDRAWAL,
                amount=Decimal("-50.00"),
                balance_after=Decimal("450.00"),
            )

    def test_negative_balance_after_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            Transaction.objects.create(
                account=self.account,
                transaction_type=Transaction.WITHDRAWAL,
                amount=Decimal("600.00"),
                balance_after=Decimal("-100.00"),
            )

    def test_valid_rows_still_saved_after_a_failed_insert(self):
        # The failed insert sits inside its own atomic block, so the test can keep using the database.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Account.objects.create(account_number="T101", name="Bad", balance=Decimal("-5.00"))
        Account.objects.create(account_number="T102", name="Good", balance=Decimal("5.00"))
        self.assertFalse(Account.objects.filter(account_number="T101").exists())
        self.assertTrue(Account.objects.filter(account_number="T102").exists())


# ---------------------------------------------------------------------------
# Step 5: banking services and transaction.atomic()
# ---------------------------------------------------------------------------

from unittest import mock

from django.test import TransactionTestCase

from . import services
from .services import (
    AccountNotFoundError,
    InsufficientBalanceError,
    InvalidAmountError,
    SameAccountTransferError,
)


def fail_on_call(original, call_number):
    """Wrap a function so that its Nth call raises an error (controlled error injection)."""
    calls = {"count": 0}

    def wrapper(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == call_number:
            raise RuntimeError("Simulated failure for the rollback test")
        return original(*args, **kwargs)

    return wrapper


class ServiceTests(TestCase):
    def setUp(self):
        self.alice = Account.objects.create(account_number="S001", name="Alice", balance=Decimal("1000.00"))
        self.bob = Account.objects.create(account_number="S002", name="Bob", balance=Decimal("500.00"))

    # --- deposit ---

    def test_deposit_success(self):
        new_balance = services.deposit(self.alice.id, Decimal("250.50"))
        self.alice.refresh_from_db()
        self.assertEqual(new_balance, Decimal("1250.50"))
        self.assertEqual(self.alice.balance, Decimal("1250.50"))
        txn = Transaction.objects.get(account=self.alice)
        self.assertEqual(txn.transaction_type, Transaction.DEPOSIT)
        self.assertEqual(txn.amount, Decimal("250.50"))
        self.assertEqual(txn.balance_after, Decimal("1250.50"))

    def test_deposit_accepts_int_and_string(self):
        services.deposit(self.alice.id, 100)
        services.deposit(self.alice.id, "0.50")
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1100.50"))

    def test_deposit_cannot_exceed_max_balance(self):
        with self.assertRaises(InvalidAmountError):
            services.deposit(self.alice.id, services.MAX_AMOUNT)
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))
        self.assertEqual(Transaction.objects.count(), 0)

    def test_deposit_to_missing_account(self):
        with self.assertRaises(AccountNotFoundError):
            services.deposit(99999, Decimal("10.00"))

    # --- withdraw ---

    def test_withdraw_success(self):
        new_balance = services.withdraw(self.alice.id, Decimal("300.00"))
        self.alice.refresh_from_db()
        self.assertEqual(new_balance, Decimal("700.00"))
        self.assertEqual(self.alice.balance, Decimal("700.00"))
        txn = Transaction.objects.get(account=self.alice)
        self.assertEqual(txn.transaction_type, Transaction.WITHDRAWAL)
        self.assertEqual(txn.balance_after, Decimal("700.00"))

    def test_withdraw_whole_balance(self):
        self.assertEqual(services.withdraw(self.bob.id, Decimal("500.00")), Decimal("0.00"))

    def test_withdraw_insufficient_balance(self):
        with self.assertRaises(InsufficientBalanceError):
            services.withdraw(self.bob.id, Decimal("500.01"))
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.balance, Decimal("500.00"))
        self.assertEqual(Transaction.objects.count(), 0)

    # --- transfer ---

    def test_transfer_success(self):
        sender_balance, receiver_balance = services.transfer(self.alice.id, self.bob.id, Decimal("400.00"))
        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertEqual((sender_balance, receiver_balance), (Decimal("600.00"), Decimal("900.00")))
        self.assertEqual(self.alice.balance, Decimal("600.00"))
        self.assertEqual(self.bob.balance, Decimal("900.00"))

        out_txn = Transaction.objects.get(account=self.alice)
        in_txn = Transaction.objects.get(account=self.bob)
        self.assertEqual(out_txn.transaction_type, Transaction.TRANSFER_OUT)
        self.assertEqual(out_txn.balance_after, Decimal("600.00"))
        self.assertEqual(in_txn.transaction_type, Transaction.TRANSFER_IN)
        self.assertEqual(in_txn.balance_after, Decimal("900.00"))

    def test_transfer_insufficient_balance(self):
        with self.assertRaises(InsufficientBalanceError):
            services.transfer(self.bob.id, self.alice.id, Decimal("1000.00"))
        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))
        self.assertEqual(self.bob.balance, Decimal("500.00"))
        self.assertEqual(Transaction.objects.count(), 0)

    def test_transfer_to_same_account_rejected(self):
        with self.assertRaises(SameAccountTransferError):
            services.transfer(self.alice.id, self.alice.id, Decimal("10.00"))
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))
        self.assertEqual(Transaction.objects.count(), 0)

    def test_transfer_to_missing_account(self):
        with self.assertRaises(AccountNotFoundError):
            services.transfer(self.alice.id, 99999, Decimal("10.00"))
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))

    def test_transfer_conserves_total_balance(self):
        total_before = self.alice.balance + self.bob.balance
        services.transfer(self.alice.id, self.bob.id, Decimal("123.45"))
        services.transfer(self.bob.id, self.alice.id, Decimal("50.05"))
        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertEqual(self.alice.balance + self.bob.balance, total_before)

    # --- invalid amounts ---

    def test_invalid_amounts_rejected(self):
        invalid_amounts = [
            0, Decimal("0.00"), -5, Decimal("-0.01"),       # zero / negative
            "NaN", "Infinity", Decimal("-Infinity"),         # non-finite
            "abc", "", None, True, 10.5,                     # not a valid money value
            "10.001", Decimal("0.005"),                      # more than 2 decimal places
            "10000000000.00",                                # bigger than the DecimalField allows
        ]
        for amount in invalid_amounts:
            with self.subTest(amount=amount):
                with self.assertRaises(InvalidAmountError):
                    services.deposit(self.alice.id, amount)
                with self.assertRaises(InvalidAmountError):
                    services.withdraw(self.alice.id, amount)
                with self.assertRaises(InvalidAmountError):
                    services.transfer(self.alice.id, self.bob.id, amount)

        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))
        self.assertEqual(self.bob.balance, Decimal("500.00"))
        self.assertEqual(Transaction.objects.count(), 0)


class RollbackTests(TransactionTestCase):
    """
    TransactionTestCase does not wrap each test in a transaction, so here the
    atomic() block inside each service is a real database transaction and the
    rollback we check is a real ROLLBACK, not a savepoint.
    """

    def setUp(self):
        self.alice = Account.objects.create(account_number="R001", name="Alice", balance=Decimal("1000.00"))
        self.bob = Account.objects.create(account_number="R002", name="Bob", balance=Decimal("500.00"))

    def assert_nothing_changed(self):
        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))
        self.assertEqual(self.bob.balance, Decimal("500.00"))
        self.assertEqual(Transaction.objects.count(), 0)

    def test_deposit_rolls_back_when_record_creation_fails(self):
        failing_create = fail_on_call(Transaction.objects.create, 1)
        with mock.patch.object(Transaction.objects, "create", side_effect=failing_create):
            with self.assertRaises(RuntimeError):
                services.deposit(self.alice.id, Decimal("100.00"))
        # The balance was saved before the failure, but it was rolled back.
        self.assert_nothing_changed()

    def test_withdraw_rolls_back_when_record_creation_fails(self):
        failing_create = fail_on_call(Transaction.objects.create, 1)
        with mock.patch.object(Transaction.objects, "create", side_effect=failing_create):
            with self.assertRaises(RuntimeError):
                services.withdraw(self.alice.id, Decimal("100.00"))
        self.assert_nothing_changed()

    def test_transfer_rolls_back_after_sender_balance_is_updated(self):
        # Call 1 of Account.save() = sender (works), call 2 = receiver (fails).
        failing_save = fail_on_call(Account.save, 2)
        with mock.patch.object(Account, "save", autospec=True, side_effect=failing_save):
            with self.assertRaises(RuntimeError):
                services.transfer(self.alice.id, self.bob.id, Decimal("300.00"))
        # Sender's deduction was undone, receiver never changed, no records left.
        self.assert_nothing_changed()

    def test_transfer_rolls_back_when_record_creation_fails(self):
        # Call 1 = TRANSFER_OUT record (works), call 2 = TRANSFER_IN record (fails).
        failing_create = fail_on_call(Transaction.objects.create, 2)
        with mock.patch.object(Transaction.objects, "create", side_effect=failing_create):
            with self.assertRaises(RuntimeError):
                services.transfer(self.alice.id, self.bob.id, Decimal("300.00"))
        # Both balances and the half-written TRANSFER_OUT record are rolled back.
        self.assert_nothing_changed()

    def test_without_atomic_a_failed_transfer_loses_money(self):
        """Contrast: the same steps WITHOUT atomic() leave the data half-updated."""
        amount = Decimal("300.00")
        sender = Account.objects.get(pk=self.alice.id)
        receiver = Account.objects.get(pk=self.bob.id)
        try:
            sender.balance -= amount
            sender.save(update_fields=["balance"])
            raise RuntimeError("Crash before the receiver is updated")
        except RuntimeError:
            pass

        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("700.00"))  # money left the sender...
        self.assertEqual(self.bob.balance, Decimal("500.00"))    # ...but never arrived
        self.assertEqual(self.alice.balance + self.bob.balance, Decimal("1200.00"))  # 300 lost


# ---------------------------------------------------------------------------
# Step 7: race condition (lost update) without row-level locking
# ---------------------------------------------------------------------------

import threading
from unittest import skipUnless

from django.db import connection

from .race_lab import run_in_parallel, unsafe_withdraw


@skipUnless(connection.vendor == "postgresql", "Concurrency tests need PostgreSQL (DB_ENGINE=postgres).")
class RaceConditionTests(TransactionTestCase):
    """
    TransactionTestCase is required: the threads use their own database
    connections, so the account must be really committed for them to see it.
    """

    START = Decimal("10000.00")
    AMOUNT = Decimal("8000.00")

    def setUp(self):
        self.account = Account.objects.create(account_number="RACE-T1", name="Race Test", balance=self.START)

    def make_synchronized_job(self, barrier):
        """A job that withdraws 8000 and waits at the barrier right after reading the balance."""
        def job():
            return unsafe_withdraw(self.account.id, self.AMOUNT, after_read=lambda balance: barrier.wait())
        return job

    def test_each_thread_uses_its_own_database_connection(self):
        barrier = threading.Barrier(2, timeout=10)

        def job():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            barrier.wait()  # both connections are open at the same time
            return pid

        results = run_in_parallel({"A": job, "B": job})
        self.assertEqual(results["A"][0], "ok")
        self.assertEqual(results["B"][0], "ok")
        self.assertNotEqual(results["A"][1], results["B"][1])

    def test_sequential_withdrawals_reject_the_second_one(self):
        """Control test: without concurrency, the balance check works."""
        self.assertEqual(unsafe_withdraw(self.account.id, self.AMOUNT), Decimal("2000.00"))
        with self.assertRaises(InsufficientBalanceError):
            unsafe_withdraw(self.account.id, self.AMOUNT)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("2000.00"))
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 1)

    def test_concurrent_unsafe_withdrawals_cause_lost_update(self):
        barrier = threading.Barrier(2, timeout=10)
        results = run_in_parallel({
            "ATM": self.make_synchronized_job(barrier),
            "Mobile": self.make_synchronized_job(barrier),
        })

        # Both withdrawals "succeeded" and both reported a balance of 2000.
        self.assertEqual(results["ATM"], ("ok", Decimal("2000.00")))
        self.assertEqual(results["Mobile"], ("ok", Decimal("2000.00")))

        self.account.refresh_from_db()
        records = Transaction.objects.filter(account=self.account)
        total_withdrawn = sum(r.amount for r in records)

        self.assertEqual(records.count(), 2)
        self.assertEqual(total_withdrawn, Decimal("16000.00"))        # more than the account ever had
        self.assertEqual(self.account.balance, Decimal("2000.00"))    # one update was lost
        self.assertNotEqual(self.account.balance, self.START - total_withdrawn)
        # The balance >= 0 constraint did not catch it: 2000 is a valid value.
        self.assertGreaterEqual(self.account.balance, 0)

    def test_real_withdraw_service_is_now_safe(self):
        """
        Step 7 showed services.withdraw() had the same race. Since Step 8 it locks
        the row, so the same "both at once" situation is handled correctly.
        (The barrier is BEFORE the service call: a barrier after taking the same
        row lock would deadlock, because the second thread could never reach it.)
        """
        barrier = threading.Barrier(2, timeout=10)

        def job():
            barrier.wait()
            return services.withdraw(self.account.id, self.AMOUNT)

        results = run_in_parallel({"ATM": job, "Mobile": job})

        outcomes = sorted(status for status, _ in results.values())
        self.assertEqual(outcomes, ["error", "ok"])
        errors = [value for status, value in results.values() if status == "error"]
        self.assertIsInstance(errors[0], InsufficientBalanceError)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("2000.00"))
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 1)


# ---------------------------------------------------------------------------
# Step 8: row-level locking with select_for_update()
# ---------------------------------------------------------------------------

from django.db import DatabaseError

from .race_lab import run_second_waits_for_first


@skipUnless(connection.vendor == "postgresql", "Row-locking tests need PostgreSQL (DB_ENGINE=postgres).")
class RowLockingTests(TransactionTestCase):
    """
    Two kinds of tests:
    - "Controlled" tests use run_second_waits_for_first(): the first transaction
      pauses while holding the lock, and we confirm via PostgreSQL that the
      second one is really waiting. The order is fixed, so results are exact.
    - "Free-running" tests start many threads at the same moment and let
      PostgreSQL decide the order. The individual order varies, but the
      totals must always be correct.
    """

    def setUp(self):
        self.a = Account.objects.create(account_number="LOCK-A", name="Account A", balance=Decimal("10000.00"))
        self.b = Account.objects.create(account_number="LOCK-B", name="Account B", balance=Decimal("5000.00"))
        self.assertLess(self.a.pk, self.b.pk)  # the lock-order test relies on this

    # --- helpers ---

    def assert_reconciles(self, account, initial_balance):
        """
        Replay the account's records in order: every balance_after must match
        the running total, and the final total must match the stored balance.
        """
        account.refresh_from_db()
        running = initial_balance
        for record in Transaction.objects.filter(account=account).order_by("id"):
            if record.transaction_type in (Transaction.DEPOSIT, Transaction.TRANSFER_IN):
                running += record.amount
            else:
                running -= record.amount
            self.assertEqual(record.balance_after, running, f"record #{record.id} does not reconcile")
        self.assertEqual(account.balance, running)

    def start_together(self, jobs):
        """Run all jobs at the same moment (barrier BEFORE any lock is taken)."""
        barrier = threading.Barrier(len(jobs), timeout=10)

        def wrap(func):
            def job():
                barrier.wait()
                return func()
            return job

        return run_in_parallel({name: wrap(func) for name, func in jobs.items()})

    def count_outcomes(self, results):
        ok = [value for status, value in results.values() if status == "ok"]
        errors = [value for status, value in results.values() if status == "error"]
        return ok, errors

    # --- withdrawals ---

    def test_second_withdrawal_waits_for_lock_and_sees_new_balance(self):
        results = run_second_waits_for_first(
            first=("ATM", lambda: services.withdraw(self.a.id, Decimal("8000.00"))),
            second=("Mobile", lambda: services.withdraw(self.a.id, Decimal("8000.00"))),
        )
        self.assertEqual(results["ATM"], ("ok", Decimal("2000.00")))
        status, error = results["Mobile"]
        self.assertEqual(status, "error")
        self.assertIsInstance(error, InsufficientBalanceError)
        self.assertIn("has 2000.00", str(error))  # it read the UPDATED balance, not 10000

        self.a.refresh_from_db()
        self.assertEqual(self.a.balance, Decimal("2000.00"))
        self.assertEqual(Transaction.objects.filter(account=self.a).count(), 1)
        self.assert_reconciles(self.a, Decimal("10000.00"))

    def test_many_concurrent_withdrawals_never_overdraw(self):
        results = self.start_together({
            f"W{i}": (lambda: services.withdraw(self.a.id, Decimal("3000.00"))) for i in range(5)
        })
        ok, errors = self.count_outcomes(results)
        self.assertEqual(len(ok), 3)  # 10000 allows exactly three withdrawals of 3000
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(isinstance(e, InsufficientBalanceError) for e in errors))
        self.assertEqual(sorted(ok), [Decimal("1000.00"), Decimal("4000.00"), Decimal("7000.00")])

        self.a.refresh_from_db()
        self.assertEqual(self.a.balance, Decimal("1000.00"))
        self.assert_reconciles(self.a, Decimal("10000.00"))

    # --- deposits ---

    def test_concurrent_deposits_wait_and_both_count(self):
        results = run_second_waits_for_first(
            first=("Salary", lambda: services.deposit(self.a.id, Decimal("1000.00"))),
            second=("Refund", lambda: services.deposit(self.a.id, Decimal("1000.00"))),
        )
        self.assertEqual(results["Salary"], ("ok", Decimal("11000.00")))
        self.assertEqual(results["Refund"], ("ok", Decimal("12000.00")))
        self.assert_reconciles(self.a, Decimal("10000.00"))
        self.assertEqual(self.a.balance, Decimal("12000.00"))

    def test_many_concurrent_deposits_lose_nothing(self):
        results = self.start_together({
            f"D{i}": (lambda: services.deposit(self.a.id, Decimal("100.00"))) for i in range(10)
        })
        ok, errors = self.count_outcomes(results)
        self.assertEqual((len(ok), len(errors)), (10, 0))
        self.a.refresh_from_db()
        self.assertEqual(self.a.balance, Decimal("11000.00"))
        self.assert_reconciles(self.a, Decimal("10000.00"))

    # --- deposit + withdrawal ---

    def test_withdrawal_waiting_behind_deposit_sees_deposit(self):
        results = run_second_waits_for_first(
            first=("Salary", lambda: services.deposit(self.a.id, Decimal("500.00"))),
            second=("ATM", lambda: services.withdraw(self.a.id, Decimal("8000.00"))),
        )
        self.assertEqual(results["Salary"], ("ok", Decimal("10500.00")))
        self.assertEqual(results["ATM"], ("ok", Decimal("2500.00")))
        self.assert_reconciles(self.a, Decimal("10000.00"))
        self.assertEqual(self.a.balance, Decimal("2500.00"))

    def test_deposit_waiting_behind_withdrawal_sees_withdrawal(self):
        results = run_second_waits_for_first(
            first=("ATM", lambda: services.withdraw(self.a.id, Decimal("8000.00"))),
            second=("Salary", lambda: services.deposit(self.a.id, Decimal("500.00"))),
        )
        self.assertEqual(results["ATM"], ("ok", Decimal("2000.00")))
        self.assertEqual(results["Salary"], ("ok", Decimal("2500.00")))
        self.assert_reconciles(self.a, Decimal("10000.00"))
        self.assertEqual(self.a.balance, Decimal("2500.00"))

    # --- transfers ---

    def test_many_concurrent_transfers_in_both_directions(self):
        jobs = {}
        for i in range(5):
            jobs[f"AtoB{i}"] = lambda: services.transfer(self.a.id, self.b.id, Decimal("100.00"))
            jobs[f"BtoA{i}"] = lambda: services.transfer(self.b.id, self.a.id, Decimal("50.00"))
        results = self.start_together(jobs)

        ok, errors = self.count_outcomes(results)
        self.assertEqual(errors, [])  # in particular: no deadlock errors
        self.assertEqual(len(ok), 10)

        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual(self.a.balance, Decimal("9750.00"))   # 10000 - 500 + 250
        self.assertEqual(self.b.balance, Decimal("5250.00"))   # 5000 + 500 - 250
        self.assertEqual(self.a.balance + self.b.balance, Decimal("15000.00"))
        self.assert_reconciles(self.a, Decimal("10000.00"))
        self.assert_reconciles(self.b, Decimal("5000.00"))

    def test_opposite_transfers_lock_lowest_id_first(self):
        """
        First: A->B, paused after locking only its FIRST row (A, the lower id).
        Second: B->A. With consistent ordering it must ALSO ask for A first, so
        it waits on A and has NOT locked B. (Locking in "from, to" order would
        lock B first, and the two transfers would deadlock.)
        """
        lock_check = {}

        def check_locks_while_second_waits():
            # From a third connection: A is locked by the first transfer...
            try:
                with transaction.atomic():
                    Account.objects.select_for_update(nowait=True).get(pk=self.a.pk)
                lock_check["a_locked"] = False
            except DatabaseError:
                lock_check["a_locked"] = True
            # ...but B is free, so the waiting B->A transfer did not grab it first.
            try:
                with transaction.atomic():
                    Account.objects.select_for_update(nowait=True).get(pk=self.b.pk)
                lock_check["b_locked"] = False
            except DatabaseError:
                lock_check["b_locked"] = True

        results = run_second_waits_for_first(
            first=("AtoB", lambda: services.transfer(self.a.id, self.b.id, Decimal("1000.00"))),
            second=("BtoA", lambda: services.transfer(self.b.id, self.a.id, Decimal("300.00"))),
            hold_after_locks=1,
            while_second_waits=check_locks_while_second_waits,
        )

        self.assertEqual(lock_check, {"a_locked": True, "b_locked": False})
        self.assertEqual(results["AtoB"], ("ok", (Decimal("9000.00"), Decimal("6000.00"))))
        self.assertEqual(results["BtoA"], ("ok", (Decimal("5700.00"), Decimal("9300.00"))))
        self.assert_reconciles(self.a, Decimal("10000.00"))
        self.assert_reconciles(self.b, Decimal("5000.00"))
        self.assertEqual(self.a.balance + self.b.balance, Decimal("15000.00"))

    # --- rollback while holding locks ---

    def fail_create_in_thread(self, thread_name, on_call=1):
        """Make Transaction.objects.create fail only in one named thread (test-only injection)."""
        real_create = Transaction.objects.create
        calls = {"count": 0}

        def create(*args, **kwargs):
            if threading.current_thread().name == thread_name:
                calls["count"] += 1
                if calls["count"] == on_call:
                    raise RuntimeError(f"Simulated failure in {thread_name}")
            return real_create(*args, **kwargs)

        return mock.patch.object(Transaction.objects, "create", side_effect=create)

    def test_rolled_back_withdrawal_releases_lock_and_waiter_sees_original_balance(self):
        with self.fail_create_in_thread("ATM"):
            results = run_second_waits_for_first(
                first=("ATM", lambda: services.withdraw(self.a.id, Decimal("8000.00"))),
                second=("Mobile", lambda: services.withdraw(self.a.id, Decimal("8000.00"))),
            )
        self.assertEqual(results["ATM"][0], "error")
        self.assertIsInstance(results["ATM"][1], RuntimeError)
        # The ATM's balance change was rolled back, so Mobile saw 10000 and succeeded.
        self.assertEqual(results["Mobile"], ("ok", Decimal("2000.00")))
        self.assertEqual(Transaction.objects.filter(account=self.a).count(), 1)
        self.assert_reconciles(self.a, Decimal("10000.00"))

    def test_rolled_back_transfer_releases_both_locks(self):
        # Fail the TRANSFER_IN record (2nd create) after both balances were saved.
        with self.fail_create_in_thread("First", on_call=2):
            results = run_second_waits_for_first(
                first=("First", lambda: services.transfer(self.a.id, self.b.id, Decimal("4000.00"))),
                second=("Second", lambda: services.transfer(self.a.id, self.b.id, Decimal("4000.00"))),
                hold_after_locks=2,
            )
        self.assertEqual(results["First"][0], "error")
        # Second ran against the ORIGINAL balances (10000 / 5000), not the rolled-back ones.
        self.assertEqual(results["Second"], ("ok", (Decimal("6000.00"), Decimal("9000.00"))))
        self.assertEqual(Transaction.objects.filter(account__in=[self.a, self.b]).count(), 2)
        self.assert_reconciles(self.a, Decimal("10000.00"))
        self.assert_reconciles(self.b, Decimal("5000.00"))
        # Both rows are free again.
        with transaction.atomic():
            Account.objects.select_for_update(nowait=True).filter(pk__in=[self.a.pk, self.b.pk]).count()


# ---------------------------------------------------------------------------
# Step 9: duplicate payment prevention (idempotency keys)
# ---------------------------------------------------------------------------

from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory

from .admin import IdempotencyRecordAdmin
from .models import IdempotencyRecord
from .services import IdempotencyConflictError, InvalidIdempotencyKeyError


def assert_account_reconciles(testcase, account, initial_balance):
    """Replay an account's records in order; every balance_after and the final balance must match."""
    account.refresh_from_db()
    running = initial_balance
    for record in Transaction.objects.filter(account=account).order_by("id"):
        if record.transaction_type in (Transaction.DEPOSIT, Transaction.TRANSFER_IN):
            running += record.amount
        else:
            running -= record.amount
        testcase.assertEqual(record.balance_after, running, f"record #{record.id} does not reconcile")
    testcase.assertEqual(account.balance, running)


class IdempotencyTests(TestCase):
    """Sequential behaviour: retries, conflicts, validation, constraints and admin."""

    def setUp(self):
        self.sender = Account.objects.create(account_number="IDEM-S", name="Sender", balance=Decimal("10000.00"))
        self.receiver = Account.objects.create(account_number="IDEM-R", name="Receiver", balance=Decimal("5000.00"))

    def balances(self):
        self.sender.refresh_from_db()
        self.receiver.refresh_from_db()
        return self.sender.balance, self.receiver.balance

    # --- sequential duplicates ---

    def test_duplicate_transfer_runs_once_and_returns_original_result(self):
        first = services.transfer(self.sender.id, self.receiver.id, Decimal("3000.00"), idempotency_key="pay-1")
        second = services.transfer(self.sender.id, self.receiver.id, Decimal("3000.00"), idempotency_key="pay-1")

        self.assertEqual(first, (Decimal("7000.00"), Decimal("8000.00")))
        self.assertEqual(second, first)
        self.assertEqual(self.balances(), (Decimal("7000.00"), Decimal("8000.00")))

        record = IdempotencyRecord.objects.get(key="pay-1")
        self.assertEqual(record.operation, IdempotencyRecord.TRANSFER)
        self.assertEqual(record.response, {"sender_balance": "7000.00", "receiver_balance": "8000.00"})
        self.assertEqual(
            sorted(record.transactions.values_list("transaction_type", flat=True)),
            [Transaction.TRANSFER_IN, Transaction.TRANSFER_OUT],
        )
        self.assertEqual(Transaction.objects.count(), 2)
        assert_account_reconciles(self, self.sender, Decimal("10000.00"))
        assert_account_reconciles(self, self.receiver, Decimal("5000.00"))

    def test_duplicate_deposit_runs_once(self):
        self.assertEqual(services.deposit(self.sender.id, "500", idempotency_key="dep-1"), Decimal("10500.00"))
        self.assertEqual(services.deposit(self.sender.id, "500.00", idempotency_key="dep-1"), Decimal("10500.00"))
        self.assertEqual(self.balances()[0], Decimal("10500.00"))
        self.assertEqual(Transaction.objects.filter(account=self.sender).count(), 1)

    def test_duplicate_withdrawal_runs_once(self):
        for _ in range(3):
            self.assertEqual(services.withdraw(self.sender.id, Decimal("8000.00"), idempotency_key="wd-1"),
                             Decimal("2000.00"))
        self.assertEqual(self.balances()[0], Decimal("2000.00"))
        self.assertEqual(Transaction.objects.filter(account=self.sender).count(), 1)

    def test_retry_returns_original_result_even_after_later_changes(self):
        services.deposit(self.sender.id, Decimal("100.00"), idempotency_key="dep-2")
        services.deposit(self.sender.id, Decimal("900.00"))  # a different, key-less payment
        self.assertEqual(services.deposit(self.sender.id, Decimal("100.00"), idempotency_key="dep-2"),
                         Decimal("10100.00"))  # the ORIGINAL answer, not today's balance
        self.assertEqual(self.balances()[0], Decimal("11000.00"))

    def test_different_keys_are_different_payments(self):
        services.withdraw(self.sender.id, Decimal("1000.00"), idempotency_key="wd-a")
        services.withdraw(self.sender.id, Decimal("1000.00"), idempotency_key="wd-b")
        self.assertEqual(self.balances()[0], Decimal("8000.00"))

    def test_calls_without_a_key_are_not_deduplicated(self):
        services.withdraw(self.sender.id, Decimal("1000.00"))
        services.withdraw(self.sender.id, Decimal("1000.00"))
        self.assertEqual(self.balances()[0], Decimal("8000.00"))
        self.assertEqual(IdempotencyRecord.objects.count(), 0)
        self.assertFalse(Transaction.objects.filter(idempotency_record__isnull=False).exists())

    # --- conflicting payloads ---

    def test_same_key_with_different_request_is_rejected(self):
        services.transfer(self.sender.id, self.receiver.id, Decimal("3000.00"), idempotency_key="pay-2")
        other = Account.objects.create(account_number="IDEM-O", name="Other", balance=Decimal("0.00"))

        conflicting_calls = {
            "different amount": lambda: services.transfer(self.sender.id, self.receiver.id, Decimal("2999.99"), idempotency_key="pay-2"),
            "different destination": lambda: services.transfer(self.sender.id, other.id, Decimal("3000.00"), idempotency_key="pay-2"),
            "swapped direction": lambda: services.transfer(self.receiver.id, self.sender.id, Decimal("3000.00"), idempotency_key="pay-2"),
            "different operation": lambda: services.withdraw(self.sender.id, Decimal("3000.00"), idempotency_key="pay-2"),
        }
        for label, call in conflicting_calls.items():
            with self.subTest(label):
                with self.assertRaises(IdempotencyConflictError):
                    call()

        self.assertEqual(self.balances(), (Decimal("7000.00"), Decimal("8000.00")))
        other.refresh_from_db()
        self.assertEqual(other.balance, Decimal("0.00"))
        self.assertEqual(Transaction.objects.count(), 2)

    # --- rollback and retries (failures leave no key behind) ---

    def test_failed_request_leaves_no_key_and_retry_can_succeed(self):
        with self.assertRaises(InsufficientBalanceError):
            services.withdraw(self.receiver.id, Decimal("6000.00"), idempotency_key="wd-retry")
        self.assertFalse(IdempotencyRecord.objects.filter(key="wd-retry").exists())

        services.deposit(self.receiver.id, Decimal("1000.00"))  # customer adds money
        self.assertEqual(services.withdraw(self.receiver.id, Decimal("6000.00"), idempotency_key="wd-retry"),
                         Decimal("0.00"))
        self.assertTrue(IdempotencyRecord.objects.filter(key="wd-retry").exists())
        assert_account_reconciles(self, self.receiver, Decimal("5000.00"))

    def test_invalid_requests_leave_no_key(self):
        with self.assertRaises(InvalidAmountError):
            services.deposit(self.sender.id, "0", idempotency_key="bad-1")
        with self.assertRaises(SameAccountTransferError):
            services.transfer(self.sender.id, self.sender.id, Decimal("1.00"), idempotency_key="bad-2")
        with self.assertRaises(AccountNotFoundError):
            services.deposit(99999, Decimal("1.00"), idempotency_key="bad-3")
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_invalid_keys_rejected(self):
        for key in ["", "   ", 123, "x" * 101]:
            with self.subTest(key=key):
                with self.assertRaises(InvalidIdempotencyKeyError):
                    services.deposit(self.sender.id, Decimal("1.00"), idempotency_key=key)
        self.assertEqual(self.balances()[0], Decimal("10000.00"))

    # --- database-level protection ---

    def test_database_rejects_duplicate_key(self):
        IdempotencyRecord.objects.create(key="db-1", operation="DEPOSIT", request_data={}, request_fingerprint="x")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                IdempotencyRecord.objects.create(key="db-1", operation="DEPOSIT", request_data={}, request_fingerprint="x")

    def test_database_rejects_empty_key(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                IdempotencyRecord.objects.create(key="", operation="DEPOSIT", request_data={}, request_fingerprint="x")

    def test_database_rejects_two_records_of_same_type_for_one_key(self):
        services.deposit(self.sender.id, Decimal("10.00"), idempotency_key="db-2")
        record = IdempotencyRecord.objects.get(key="db-2")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Transaction.objects.create(account=self.sender, transaction_type=Transaction.DEPOSIT,
                                           amount=Decimal("10.00"), balance_after=Decimal("10020.00"),
                                           idempotency_record=record)

    # --- admin ---

    def test_admin_is_view_only(self):
        self.assertTrue(django_admin.site.is_registered(IdempotencyRecord))
        model_admin = django_admin.site._registry[IdempotencyRecord]
        self.assertIsInstance(model_admin, IdempotencyRecordAdmin)

        request = RequestFactory().get("/admin/")
        request.user = get_user_model()(username="tester", is_staff=True, is_superuser=True)
        record = IdempotencyRecord.objects.create(key="adm-1", operation="DEPOSIT", request_data={}, request_fingerprint="x")
        self.assertTrue(model_admin.has_view_permission(request, record))
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, record))
        self.assertFalse(model_admin.has_delete_permission(request, record))


@skipUnless(connection.vendor == "postgresql", "Concurrent idempotency tests need PostgreSQL (DB_ENGINE=postgres).")
class ConcurrentIdempotencyTests(TransactionTestCase):
    """Same key submitted at the same time from separate connections."""

    def setUp(self):
        self.sender = Account.objects.create(account_number="CIDEM-S", name="Sender", balance=Decimal("10000.00"))
        self.receiver = Account.objects.create(account_number="CIDEM-R", name="Receiver", balance=Decimal("5000.00"))

    def transfer_job(self, amount="3000.00", key="click-1"):
        return lambda: services.transfer(self.sender.id, self.receiver.id, Decimal(amount), idempotency_key=key)

    def assert_one_transfer_happened(self):
        self.sender.refresh_from_db()
        self.receiver.refresh_from_db()
        self.assertEqual((self.sender.balance, self.receiver.balance), (Decimal("7000.00"), Decimal("8000.00")))
        self.assertEqual(IdempotencyRecord.objects.count(), 1)
        self.assertEqual(Transaction.objects.count(), 2)
        assert_account_reconciles(self, self.sender, Decimal("10000.00"))
        assert_account_reconciles(self, self.receiver, Decimal("5000.00"))

    def test_double_click_second_request_waits_then_returns_same_result(self):
        """The 2nd request blocks on the UNIQUE key insert until the 1st commits, then replays."""
        results = run_second_waits_for_first(
            first=("Click1", self.transfer_job()),
            second=("Click2", self.transfer_job()),
        )
        expected = ("ok", (Decimal("7000.00"), Decimal("8000.00")))
        self.assertEqual(results["Click1"], expected)
        self.assertEqual(results["Click2"], expected)
        self.assert_one_transfer_happened()

    def test_ten_simultaneous_submissions_with_same_key(self):
        barrier = threading.Barrier(10, timeout=10)

        def job():
            barrier.wait()
            return services.transfer(self.sender.id, self.receiver.id, Decimal("3000.00"), idempotency_key="click-10")

        results = run_in_parallel({f"Req{i}": job for i in range(10)})
        self.assertEqual(set(results.values()), {("ok", (Decimal("7000.00"), Decimal("8000.00")))})
        self.assert_one_transfer_happened()

    def test_concurrent_conflicting_request_is_rejected_after_waiting(self):
        results = run_second_waits_for_first(
            first=("Original", self.transfer_job("3000.00", "click-2")),
            second=("Tampered", self.transfer_job("2000.00", "click-2")),
        )
        self.assertEqual(results["Original"], ("ok", (Decimal("7000.00"), Decimal("8000.00"))))
        self.assertEqual(results["Tampered"][0], "error")
        self.assertIsInstance(results["Tampered"][1], IdempotencyConflictError)
        self.assert_one_transfer_happened()

    def test_failed_first_request_rolls_back_key_and_waiting_retry_runs(self):
        """1st request crashes while holding the key: its key is rolled back, so the 2nd one really runs."""
        real_create = Transaction.objects.create

        def create(*args, **kwargs):
            if threading.current_thread().name == "Crashing" and kwargs.get("transaction_type") == Transaction.TRANSFER_IN:
                raise RuntimeError("Simulated crash after TRANSFER_OUT")
            return real_create(*args, **kwargs)

        with mock.patch.object(Transaction.objects, "create", side_effect=create):
            results = run_second_waits_for_first(
                first=("Crashing", self.transfer_job(key="click-3")),
                second=("Retry", self.transfer_job(key="click-3")),
            )
        self.assertEqual(results["Crashing"][0], "error")
        self.assertIsInstance(results["Crashing"][1], RuntimeError)
        self.assertEqual(results["Retry"], ("ok", (Decimal("7000.00"), Decimal("8000.00"))))
        self.assert_one_transfer_happened()

    def test_crash_leaves_no_key_and_later_retry_succeeds(self):
        with mock.patch.object(services, "save_response", side_effect=RuntimeError("Crash before saving result")):
            with self.assertRaises(RuntimeError):
                services.transfer(self.sender.id, self.receiver.id, Decimal("3000.00"), idempotency_key="click-4")
        self.assertEqual(IdempotencyRecord.objects.count(), 0)
        self.assertEqual(Transaction.objects.count(), 0)
        self.sender.refresh_from_db()
        self.assertEqual(self.sender.balance, Decimal("10000.00"))

        self.assertEqual(self.transfer_job(key="click-4")(), (Decimal("7000.00"), Decimal("8000.00")))
        self.assertEqual(self.transfer_job(key="click-4")(), (Decimal("7000.00"), Decimal("8000.00")))
        self.assert_one_transfer_happened()


# ---------------------------------------------------------------------------
# Step 10: F expressions (database-level arithmetic)
# ---------------------------------------------------------------------------

from django.db.models import F
from django.test.utils import CaptureQueriesContext

from .f_expression_lab import f_deposit, f_withdraw, unsafe_python_deposit


class FExpressionTests(TestCase):
    """Sequential behaviour of the F expression lab functions."""

    def setUp(self):
        self.account = Account.objects.create(account_number="FX-1", name="F Test", balance=Decimal("10000.00"))

    def test_f_deposit_adds_and_records_balance_after(self):
        self.assertEqual(f_deposit(self.account.id, Decimal("1000.00")), Decimal("11000.00"))
        record = Transaction.objects.get(account=self.account)
        self.assertEqual((record.transaction_type, record.amount, record.balance_after),
                         (Transaction.DEPOSIT, Decimal("1000.00"), Decimal("11000.00")))
        assert_account_reconciles(self, self.account, Decimal("10000.00"))

    def test_f_deposit_sends_database_arithmetic(self):
        with CaptureQueriesContext(connection) as queries:
            f_deposit(self.account.id, Decimal("1.00"))
        update = next(q["sql"] for q in queries.captured_queries if q["sql"].startswith("UPDATE"))
        self.assertIn('"balance" + ', update)   # SET balance = (balance + 1.00)

    def test_python_save_sends_a_fixed_number(self):
        with CaptureQueriesContext(connection) as queries:
            unsafe_python_deposit(self.account.id, Decimal("1.00"))
        update = next(q["sql"] for q in queries.captured_queries if q["sql"].startswith("UPDATE"))
        self.assertNotIn('"balance" + ', update)
        self.assertIn("10001.00", update)        # SET balance = 10001.00

    def test_conditional_withdraw_success_and_rejection(self):
        self.assertEqual(f_withdraw(self.account.id, Decimal("8000.00")), Decimal("2000.00"))
        with self.assertRaises(InsufficientBalanceError) as raised:
            f_withdraw(self.account.id, Decimal("2000.01"))
        self.assertIn("has 2000.00", str(raised.exception))
        self.assertEqual(f_withdraw(self.account.id, Decimal("2000.00")), Decimal("0.00"))  # exact balance is fine
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 2)
        assert_account_reconciles(self, self.account, Decimal("10000.00"))

    def test_missing_account_and_invalid_amounts(self):
        with self.assertRaises(AccountNotFoundError):
            f_deposit(99999, Decimal("1.00"))
        with self.assertRaises(AccountNotFoundError):
            f_withdraw(99999, Decimal("1.00"))
        for bad in ["0", "-1", "1.001", 1.5, "abc"]:
            with self.subTest(amount=bad):
                with self.assertRaises(InvalidAmountError):
                    f_deposit(self.account.id, bad)
                with self.assertRaises(InvalidAmountError):
                    f_withdraw(self.account.id, bad)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_deposit_cannot_exceed_max_balance(self):
        with self.assertRaises(InvalidAmountError):
            f_deposit(self.account.id, services.MAX_AMOUNT)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("10000.00"))

    def test_rollback_undoes_the_f_update(self):
        for func in (f_deposit, f_withdraw):
            with self.subTest(func=func.__name__):
                with mock.patch.object(Transaction.objects, "create", side_effect=RuntimeError("record failed")):
                    with self.assertRaises(RuntimeError):
                        func(self.account.id, Decimal("500.00"))
                self.account.refresh_from_db()
                self.assertEqual(self.account.balance, Decimal("10000.00"))
        self.assertEqual(Transaction.objects.count(), 0)

    def test_update_leaves_existing_objects_stale(self):
        stale = Account.objects.get(pk=self.account.pk)
        Account.objects.filter(pk=self.account.pk).update(balance=F("balance") + Decimal("1000.00"))
        self.assertEqual(stale.balance, Decimal("10000.00"))    # Python object did not change
        stale.refresh_from_db()
        self.assertEqual(stale.balance, Decimal("11000.00"))    # the database did

    def test_services_are_unchanged_and_still_lock(self):
        """Step 10 must not replace the Step 8/9 services: they still use select_for_update()."""
        with CaptureQueriesContext(connection) as queries:
            services.deposit(self.account.id, Decimal("1.00"), idempotency_key="fx-keep-1")
        sql = " ".join(q["sql"] for q in queries.captured_queries)
        if connection.vendor == "postgresql":
            self.assertIn("FOR UPDATE", sql)
        self.assertIn("account_idempotencyrecord", sql)


@skipUnless(connection.vendor == "postgresql", "Concurrent F expression tests need PostgreSQL (DB_ENGINE=postgres).")
class ConcurrentFExpressionTests(TransactionTestCase):

    START = Decimal("10000.00")

    def setUp(self):
        self.account = Account.objects.create(account_number="CFX-1", name="Concurrent F", balance=self.START)

    def run_together(self, funcs):
        """Start all functions at the same moment (barrier BEFORE any update)."""
        barrier = threading.Barrier(len(funcs), timeout=15)

        def wrap(func):
            def job():
                barrier.wait()
                return func()
            return job

        return run_in_parallel({f"T{i}": wrap(func) for i, func in enumerate(funcs)})

    def test_python_read_modify_save_loses_updates(self):
        """Comparison: all 10 read 10000 before anyone writes, so 9 deposits are lost."""
        barrier = threading.Barrier(10, timeout=15)
        results = run_in_parallel({
            f"T{i}": (lambda: unsafe_python_deposit(self.account.id, Decimal("1000.00"), after_read=lambda _: barrier.wait()))
            for i in range(10)
        })
        self.assertEqual({status for status, _ in results.values()}, {"ok"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("11000.00"))
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 10)

    def test_ten_concurrent_f_deposits_reach_20000(self):
        results = self.run_together([lambda: f_deposit(self.account.id, Decimal("1000.00"))] * 10)
        returned = sorted(value for status, value in results.values() if status == "ok")
        self.assertEqual(len(returned), 10)
        self.assertEqual(returned, [Decimal("11000.00") + Decimal("1000.00") * i for i in range(10)])

        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("20000.00"))
        afters = sorted(Transaction.objects.filter(account=self.account).values_list("balance_after", flat=True))
        self.assertEqual(afters, returned)  # every record has its own correct balance_after
        assert_account_reconciles(self, self.account, self.START)

    def test_concurrent_conditional_withdrawals_never_overdraw(self):
        results = self.run_together([lambda: f_withdraw(self.account.id, Decimal("3000.00"))] * 5)
        ok = sorted(value for status, value in results.values() if status == "ok")
        errors = [value for status, value in results.values() if status == "error"]
        self.assertEqual(ok, [Decimal("1000.00"), Decimal("4000.00"), Decimal("7000.00")])
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(isinstance(e, InsufficientBalanceError) for e in errors))
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("1000.00"))
        assert_account_reconciles(self, self.account, self.START)

    def test_concurrent_mixed_deposits_and_withdrawals_reconcile(self):
        funcs = ([lambda: f_deposit(self.account.id, Decimal("500.00"))] * 6
                 + [lambda: f_withdraw(self.account.id, Decimal("1500.00"))] * 6)
        results = self.run_together(funcs)
        # 6 x 1500 = 9000 fits in 10000 even if every withdrawal runs before any deposit,
        # so all 12 must succeed in ANY order.
        self.assertEqual({status for status, _ in results.values()}, {"ok"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("4000.00"))  # 10000 + 3000 - 9000
        assert_account_reconciles(self, self.account, self.START)

    def test_failed_deposit_rolls_back_while_others_commit(self):
        real_create = Transaction.objects.create

        def create(*args, **kwargs):
            if threading.current_thread().name == "T0":
                raise RuntimeError("record failed in T0")
            return real_create(*args, **kwargs)

        with mock.patch.object(Transaction.objects, "create", side_effect=create):
            results = self.run_together([lambda: f_deposit(self.account.id, Decimal("1000.00"))] * 5)

        self.assertEqual(results["T0"][0], "error")
        self.assertEqual(sum(1 for status, _ in results.values() if status == "ok"), 4)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("14000.00"))  # T0's +1000 was rolled back
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 4)
        assert_account_reconciles(self, self.account, self.START)


# ---------------------------------------------------------------------------
# Step 11: Django Channels WebSocket connection
# ---------------------------------------------------------------------------

from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import HttpCommunicator, WebsocketCommunicator
from django.conf import settings

from django.test import override_settings

from bankpractice.asgi import application as asgi_application
from .consumers import CLOSE_NOT_ALLOWED, NOTIFICATIONS_GROUP

# Every test run gets its OWN Redis key prefix (set for the whole run by
# bankpractice.test_runner), so tests never touch the real project's channel
# data and nothing is ever flushed. In-memory layers are used unchanged.
from bankpractice.test_runner import TEST_CHANNEL_PREFIX, delete_keys_with_prefix, isolated_channel_layers


def uses_redis_layer():
    return settings.CHANNEL_LAYERS["default"]["BACKEND"] == "channels_redis.core.RedisChannelLayer"


def group_size(group):
    """How many channels are in a group - works for the in-memory AND the Redis layer."""
    layer = get_channel_layer()
    if hasattr(layer, "groups"):  # InMemoryChannelLayer
        return len(layer.groups.get(group, {}))
    import redis
    client = redis.Redis.from_url(settings.REDIS_URL)
    try:
        return client.zcard(layer._group_key(group))  # Redis sorted set <prefix>:group:<name>
    finally:
        client.close()


def delete_test_prefix_keys():
    """Remove ONLY the keys created under this run's test prefix (never FLUSHDB/FLUSHALL)."""
    return delete_keys_with_prefix(TEST_CHANNEL_PREFIX)


# ---------------------------------------------------------------------------
# Step 14D.1: per-test channel-layer and WebSocket isolation
# ---------------------------------------------------------------------------

import asyncio
import functools
import inspect

from channels.layers import channel_layers


def reset_channel_layers():
    """Forget cached layer instances; the next get_channel_layer() builds a new one
    from the CURRENT settings (same isolated test prefix). Redis data is untouched."""
    channel_layers.backends = {}


class WebSocketIsolationMixin:
    """
    Root cause of the old intermittent ChatConsumerTests timeouts (Step 14D.1):

    Each async test method runs in its OWN event loop (Django wraps it in
    async_to_sync), but every test of a class shared ONE cached RedisChannelLayer.
    channels_redis keeps asyncio objects on that instance. When a consumer is
    disconnected/cancelled while its receive() is waiting for the per-channel
    "clean" lock (a message clean-up task still holds it), ChannelLock never
    decrements its wait count, so that lock is never discarded and stays bound to
    the finished event loop. The next test whose consumer had to wait for the same
    lock crashed with "Lock ... is bound to a different event loop": the consumer
    stopped answering (TimeoutError in test_ping_pong) and, because the failed test
    never disconnected its sockets, stale members stayed in the Redis group and
    broke the group-size assertions of the following tests.

    This mixin makes every async test:
      1. start and finish with a NEW channel-layer instance (same isolated
         prefix), and close that instance's connections inside the test's own
         loop, so no loop-bound object can reach another test's loop;
      2. disconnect every communicator registered with self.track(...) inside the
         test's own loop - also when an assertion fails - so no consumer or group
         membership outlives its test;
      3. report a consumer that crashed or could not be disconnected: as a test
         failure when the test otherwise passed, or as a note on the original
         failure. Nothing is hidden and no assertion or timeout is changed.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for name, member in list(vars(cls).items()):
            if name.startswith("test") and inspect.iscoroutinefunction(member):
                setattr(cls, name, _run_with_websocket_isolation(member))

    def track(self, communicator):
        self._tracked_sockets.append(communicator)
        return communicator

    async def _disconnect_tracked_sockets(self):
        problems = []
        sockets, self._tracked_sockets = self._tracked_sockets, []
        for communicator in reversed(sockets):
            path = communicator.scope.get("path", "?")
            future = communicator._future  # None = the application was never started
            if future is None:
                continue
            if not future.done():
                try:
                    await communicator.disconnect()
                except BaseException as exc:  # includes errors the consumer raised while closing
                    problems.append(f"{path}: consumer failed while disconnecting: {exc!r}")
            elif not future.cancelled() and future.exception() is not None:
                problems.append(f"{path}: consumer crashed: {future.exception()!r}")
        return problems

    async def _close_channel_layer(self):
        layer = channel_layers.backends.get("default")
        close_pools = getattr(layer, "close_pools", None)  # Redis only: waits for clean-ups, closes connections
        if close_pools is not None:
            await close_pools()


def _run_with_websocket_isolation(test):
    @functools.wraps(test)
    async def run(self, *args, **kwargs):
        self._tracked_sockets = []
        reset_channel_layers()
        try:
            try:
                await test(self, *args, **kwargs)
            except BaseException as failure:
                for problem in await self._disconnect_tracked_sockets():
                    failure.add_note(f"WebSocket cleanup: {problem}")
                raise
            problems = await self._disconnect_tracked_sockets()
            if problems:
                self.fail("WebSocket cleanup found problems:\n" + "\n".join(problems))
        finally:
            try:
                await self._close_channel_layer()
            finally:
                reset_channel_layers()
    return run


@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class WebSocketNotificationTests(WebSocketIsolationMixin, TransactionTestCase):
    """
    TransactionTestCase, because Channels loads the session and user from the
    database in a worker thread, which cannot see uncommitted TestCase data.
    The tests talk to the REAL ASGI application, including origin validation
    and session authentication.
    """

    PATH = "/ws/notifications/"
    GOOD_ORIGIN = b"http://127.0.0.1:8001"

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        # password=None -> unusable password: force_login() does not need one, and it
        # skips slow password hashing (Django hashes with ~1 million PBKDF2 rounds).
        User = get_user_model()
        self.staff = User.objects.create_user("ws_staff", password=None, is_staff=True)
        self.customer = User.objects.create_user("ws_customer", password=None, is_staff=False)
        self.inactive_staff = User.objects.create_user("ws_inactive", password=None,
                                                       is_staff=True, is_active=False)

    def session_cookie_for(self, user):
        self.client.force_login(user)
        return self.client.cookies[settings.SESSION_COOKIE_NAME].value

    async def communicator(self, user=None, origin=GOOD_ORIGIN, cookie=None):
        headers = [(b"host", b"127.0.0.1:8001")]
        if origin is not None:
            headers.append((b"origin", origin))
        if user is not None:
            cookie = await database_sync_to_async(self.session_cookie_for)(user)
        if cookie is not None:
            headers.append((b"cookie", f"{settings.SESSION_COOKIE_NAME}={cookie}".encode()))
        return self.track(WebsocketCommunicator(asgi_application, self.PATH, headers=headers))

    # --- accepted connection ---

    async def test_staff_user_connects_and_gets_confirmation(self):
        communicator = await self.communicator(user=self.staff)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        self.assertEqual(await communicator.receive_json_from(), {
            "type": "connection.established",
            "message": "WebSocket connection established",
        })
        await communicator.disconnect()

    async def test_superuser_connects(self):
        superuser = await database_sync_to_async(get_user_model().objects.create_superuser)(
            "ws_super", password=None)
        communicator = await self.communicator(user=superuser)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        await communicator.receive_json_from()
        await communicator.disconnect()

    async def test_ping_pong(self):
        communicator = await self.communicator(user=self.staff)
        await communicator.connect()
        await communicator.receive_json_from()
        for _ in range(3):  # the connection stays usable
            await communicator.send_json_to({"type": "ping"})
            self.assertEqual(await communicator.receive_json_from(), {"type": "pong"})
        await communicator.disconnect()

    # --- rejected connections ---

    async def assert_rejected(self, communicator):
        connected, code = await communicator.connect()
        self.assertFalse(connected)
        return code

    async def test_unauthenticated_connection_rejected(self):
        code = await self.assert_rejected(await self.communicator(user=None))
        self.assertEqual(code, CLOSE_NOT_ALLOWED)

    async def test_invalid_session_cookie_rejected(self):
        code = await self.assert_rejected(await self.communicator(cookie="not-a-real-session"))
        self.assertEqual(code, CLOSE_NOT_ALLOWED)

    async def test_non_staff_user_rejected(self):
        code = await self.assert_rejected(await self.communicator(user=self.customer))
        self.assertEqual(code, CLOSE_NOT_ALLOWED)

    async def test_inactive_staff_user_rejected(self):
        await self.assert_rejected(await self.communicator(user=self.inactive_staff))

    async def test_foreign_origin_rejected_even_for_staff(self):
        await self.assert_rejected(await self.communicator(user=self.staff, origin=b"http://evil.example.com"))

    async def test_missing_origin_rejected(self):
        await self.assert_rejected(await self.communicator(user=self.staff, origin=None))

    async def test_localhost_origin_allowed(self):
        communicator = await self.communicator(user=self.staff, origin=b"http://localhost:8001")
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        await communicator.disconnect()

    # --- invalid messages ---

    async def test_invalid_messages_get_errors_and_connection_survives(self):
        communicator = await self.communicator(user=self.staff)
        await communicator.connect()
        await communicator.receive_json_from()

        bad_messages = [
            ("text", "this is not json"),
            ("text", "[1, 2, 3]"),
            ("text", '{"type": "transfer", "amount": 1000}'),
            ("text", '{"no_type": true}'),
            ("text", '{"type": "ping", "padding": "' + "x" * 2000 + '"}'),
            ("bytes", b"\x00\x01binary"),
        ]
        for kind, payload in bad_messages:
            with self.subTest(payload=str(payload)[:40]):
                if kind == "text":
                    await communicator.send_to(text_data=payload)
                else:
                    await communicator.send_to(bytes_data=payload)
                reply = await communicator.receive_json_from()
                self.assertEqual(reply["type"], "error")
                self.assertIn("message", reply)

        await communicator.send_json_to({"type": "ping"})  # still works afterwards
        self.assertEqual(await communicator.receive_json_from(), {"type": "pong"})
        await communicator.disconnect()

    # --- clean disconnect ---

    async def test_disconnect_leaves_notification_group(self):
        communicator = await self.communicator(user=self.staff)
        await communicator.connect()
        await communicator.receive_json_from()
        self.assertEqual(group_size(NOTIFICATIONS_GROUP), 1)

        await communicator.disconnect()
        await communicator.wait()  # the consumer has fully finished
        self.assertEqual(group_size(NOTIFICATIONS_GROUP), 0)

    async def test_rejected_connection_never_joins_group(self):
        await self.assert_rejected(await self.communicator(user=self.customer))
        self.assertEqual(group_size(NOTIFICATIONS_GROUP), 0)

    async def test_no_sensitive_data_in_messages(self):
        cookie = await database_sync_to_async(self.session_cookie_for)(self.staff)
        communicator = await self.communicator(cookie=cookie)
        await communicator.connect()
        welcome = await communicator.receive_output()
        await communicator.send_json_to({"type": "ping"})
        pong = await communicator.receive_output()
        await communicator.disconnect()
        everything_sent = welcome["text"] + pong["text"]
        for secret in (cookie, "password", "sessionid", "balance", "ws_staff"):
            self.assertNotIn(secret, everything_sent)

    # --- HTTP still works through the same ASGI application ---

    async def test_http_admin_still_served_by_asgi(self):
        login = HttpCommunicator(asgi_application, "GET", "/admin/login/", headers=[(b"host", b"127.0.0.1")])
        response = await login.get_response()
        self.assertEqual(response["status"], 200)

        admin_index = HttpCommunicator(asgi_application, "GET", "/admin/", headers=[(b"host", b"127.0.0.1")])
        response = await admin_index.get_response()
        self.assertEqual(response["status"], 302)  # anonymous -> redirected to login

    def test_admin_works_for_staff_via_test_client(self):
        self.client.force_login(get_user_model().objects.create_superuser("ws_admin", password=None))
        for url in ["/admin/", "/admin/account/account/", "/admin/account/transaction/",
                    "/admin/account/idempotencyrecord/"]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_settings(self):
        self.assertEqual(settings.ASGI_APPLICATION, "bankpractice.asgi.application")
        self.assertIn(settings.CHANNEL_LAYERS["default"]["BACKEND"],
                      ["channels_redis.core.RedisChannelLayer", "channels.layers.InMemoryChannelLayer"])
        self.assertEqual(settings.INSTALLED_APPS[0], "daphne")


# ---------------------------------------------------------------------------
# Step 11B: Redis channel layer (cross-process message distribution)
# ---------------------------------------------------------------------------

import asyncio
import os
import subprocess
import sys

from channels_redis.core import RedisChannelLayer

# A tiny separate Python program: it starts Django (reading the same settings),
# and broadcasts one test event to a group through the channel layer.
SEND_FROM_ANOTHER_PROCESS = """
import os, sys, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bankpractice.settings")
django.setup()
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
group, message = sys.argv[1], sys.argv[2]
async_to_sync(get_channel_layer().group_send)(group, {"type": "lab.test_event", "message": message})
print(os.getpid())
"""


@skipUnless(uses_redis_layer(), "Redis channel layer tests need CHANNEL_LAYER_BACKEND=redis and a running Redis.")
@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class RedisChannelLayerTests(WebSocketIsolationMixin, TransactionTestCase):

    PATH = "/ws/notifications/"
    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        User = get_user_model()
        self.staff_users = [User.objects.create_user(f"redis_staff{i}", password=None, is_staff=True) for i in range(3)]
        self.customer = User.objects.create_user("redis_customer", password=None, is_staff=False)

    def session_cookie_for(self, user):
        client = self.client_class()
        client.force_login(user)
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    async def connect_as(self, user):
        cookie = await database_sync_to_async(self.session_cookie_for)(user)
        headers = self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={cookie}".encode())]
        communicator = self.track(WebsocketCommunicator(asgi_application, self.PATH, headers=headers))
        connected, _ = await communicator.connect()
        return communicator, connected

    def send_from_another_process(self, message):
        env = {**os.environ, "CHANNELS_REDIS_PREFIX": TEST_CHANNEL_PREFIX}  # same isolated prefix
        result = subprocess.run(
            [sys.executable, "-c", SEND_FROM_ANOTHER_PROCESS, NOTIFICATIONS_GROUP, message],
            cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return int(result.stdout.strip().splitlines()[-1])

    # --- the layer itself ---

    def test_layer_is_redis_with_isolated_prefix(self):
        layer = get_channel_layer()
        self.assertIsInstance(layer, RedisChannelLayer)
        self.assertEqual(layer.prefix, TEST_CHANNEL_PREFIX)
        self.assertTrue(layer.prefix.startswith("bankpractice:test:"))
        # Inside override_settings, settings.CHANNEL_LAYERS is the TEST config, so
        # compare with the real project prefix from the environment instead.
        self.assertNotEqual(layer.prefix, os.environ.get("CHANNELS_REDIS_PREFIX", "bankpractice:channels"))

    async def test_send_and_receive_through_redis(self):
        layer = get_channel_layer()
        channel = await layer.new_channel()
        await layer.send(channel, {"type": "lab.test_event", "message": "direct"})
        self.assertEqual(await asyncio.wait_for(layer.receive(channel), 5),
                         {"type": "lab.test_event", "message": "direct"})

    async def test_group_send_reaches_group_members(self):
        layer = get_channel_layer()
        channels = [await layer.new_channel() for _ in range(2)]
        for channel in channels:
            await layer.group_add("lab-group", channel)
        await layer.group_send("lab-group", {"type": "lab.test_event", "message": "to group"})
        for channel in channels:
            self.assertEqual((await asyncio.wait_for(layer.receive(channel), 5))["message"], "to group")
        for channel in channels:
            await layer.group_discard("lab-group", channel)

    # --- WebSockets + another process ---

    async def test_message_from_another_process_reaches_all_staff_websockets(self):
        clients = []
        for user in self.staff_users:
            communicator, connected = await self.connect_as(user)
            self.assertTrue(connected)
            self.assertEqual((await communicator.receive_json_from())["type"], "connection.established")
            clients.append(communicator)
        self.assertEqual(group_size(NOTIFICATIONS_GROUP), 3)

        sender_pid = await database_sync_to_async(self.send_from_another_process)("hello from another process")
        self.assertNotEqual(sender_pid, os.getpid())  # it really was a different process

        for communicator in clients:
            self.assertEqual(await communicator.receive_json_from(timeout=5),
                             {"type": "lab.test_event", "message": "hello from another process"})
            await communicator.send_json_to({"type": "ping"})  # ping/pong still works
            self.assertEqual(await communicator.receive_json_from(), {"type": "pong"})

        for communicator in clients:
            await communicator.disconnect()
            await communicator.wait()
        self.assertEqual(group_size(NOTIFICATIONS_GROUP), 0)  # disconnects cleaned up Redis

    async def test_unauthorized_clients_never_join_or_receive(self):
        staff, connected = await self.connect_as(self.staff_users[0])
        self.assertTrue(connected)
        await staff.receive_json_from()

        customer, customer_connected = await self.connect_as(self.customer)
        anonymous = self.track(WebsocketCommunicator(asgi_application, self.PATH, headers=self.HEADERS))
        anonymous_connected, _ = await anonymous.connect()
        self.assertFalse(customer_connected)
        self.assertFalse(anonymous_connected)
        self.assertEqual(group_size(NOTIFICATIONS_GROUP), 1)  # only the staff member

        await database_sync_to_async(self.send_from_another_process)("staff only")
        self.assertEqual((await staff.receive_json_from(timeout=5))["message"], "staff only")
        self.assertTrue(await customer.receive_nothing(timeout=0.5))
        self.assertTrue(await anonymous.receive_nothing(timeout=0.5))
        await staff.disconnect()

    async def test_group_data_is_stored_in_redis_under_test_prefix(self):
        import redis
        communicator, connected = await self.connect_as(self.staff_users[0])
        self.assertTrue(connected)
        await communicator.receive_json_from()

        client = redis.Redis.from_url(settings.REDIS_URL)
        try:
            group_key = f"{TEST_CHANNEL_PREFIX}:group:{NOTIFICATIONS_GROUP}"
            self.assertEqual(client.zcard(group_key), 1)
            ttl = client.ttl(group_key)
            self.assertTrue(0 < ttl <= 86400)  # group entries expire (channels_redis default 1 day)
        finally:
            client.close()
        await communicator.disconnect()


# ---------------------------------------------------------------------------
# Step 12: real-time banking transaction notifications
# ---------------------------------------------------------------------------

import json
import uuid as _uuid_module
from datetime import datetime, timedelta

from django.contrib.sessions.models import Session
from django.utils import timezone

from . import notifications


class CaptureEvents:
    """
    Replace notifications.send_event with a recorder (no Redis needed).
    on_commit() only calls send_event AFTER a commit, so whatever lands in
    .events was really committed. Works across threads (patch is global).
    """

    def __enter__(self):
        self.events = []
        self.lock = threading.Lock()

        def record(event):
            with self.lock:
                self.events.append(event)
            return True

        self.patcher = mock.patch.object(notifications, "send_event", side_effect=record)
        self.patcher.start()
        return self

    def __exit__(self, *exc):
        self.patcher.stop()


SAFE_EVENT_KEYS = {"event_id", "type", "operation", "amount", "success", "reference", "timestamp", "message"}


class BankingNotificationPublishingTests(TransactionTestCase):
    """When events are (and are NOT) published. TransactionTestCase: real commits/rollbacks."""

    def setUp(self):
        self.alice = Account.objects.create(account_number="NTFY1001", name="Alice Secret", balance=Decimal("1000.00"))
        self.bob = Account.objects.create(account_number="NTFY2002", name="Bob Secret", balance=Decimal("500.00"))

    # --- one event per successful operation, with a safe payload ---

    def assert_safe_payload(self, event):
        text = json.dumps(event)
        for secret in ("NTFY1001", "NTFY2002", "Alice Secret", "Bob Secret", "balance", "password",
                       "sessionid", settings.SESSION_COOKIE_NAME, "csrf", "token"):
            self.assertNotIn(secret, text)
        uuid_obj = _uuid_module.UUID(event["event_id"])
        self.assertEqual(str(uuid_obj), event["event_id"])
        self.assertIs(event["success"], True)
        self.assertIsInstance(event["amount"], str)
        self.assertIsNotNone(datetime.fromisoformat(event["timestamp"]).tzinfo)
        self.assertTrue(event["message"])

    def test_deposit_publishes_one_correct_event(self):
        with CaptureEvents() as captured:
            services.deposit(self.alice.id, Decimal("250.00"))
        self.assertEqual(len(captured.events), 1)
        event = captured.events[0]
        record = Transaction.objects.get(account=self.alice, transaction_type="DEPOSIT")
        self.assertEqual(set(event), SAFE_EVENT_KEYS | {"account"})
        self.assertEqual(event["type"], "banking.deposit.success")
        self.assertEqual(event["operation"], "DEPOSIT")
        self.assertEqual(event["amount"], "250.00")
        self.assertEqual(event["account"], "****1001")
        self.assertEqual(event["reference"], f"TXN-{record.pk:06d}")
        self.assertEqual(event["timestamp"], record.created_at.isoformat())
        self.assertEqual(event["message"], "Deposit of 250.00 to account ****1001 completed.")
        self.assert_safe_payload(event)

    def test_withdrawal_publishes_one_correct_event(self):
        with CaptureEvents() as captured:
            services.withdraw(self.alice.id, Decimal("100.50"))
        self.assertEqual(len(captured.events), 1)
        event = captured.events[0]
        record = Transaction.objects.get(account=self.alice, transaction_type="WITHDRAWAL")
        self.assertEqual(set(event), SAFE_EVENT_KEYS | {"account"})
        self.assertEqual(event["type"], "banking.withdrawal.success")
        self.assertEqual(event["operation"], "WITHDRAWAL")
        self.assertEqual(event["amount"], "100.50")
        self.assertEqual(event["reference"], f"TXN-{record.pk:06d}")
        self.assertEqual(event["message"], "Withdrawal of 100.50 from account ****1001 completed.")
        self.assert_safe_payload(event)

    def test_transfer_publishes_exactly_one_event_for_two_rows(self):
        with CaptureEvents() as captured:
            services.transfer(self.alice.id, self.bob.id, Decimal("300.00"))
        self.assertEqual(len(captured.events), 1)
        event = captured.events[0]
        out_record = Transaction.objects.get(transaction_type="TRANSFER_OUT")
        in_record = Transaction.objects.get(transaction_type="TRANSFER_IN")
        self.assertEqual(set(event), SAFE_EVENT_KEYS | {"related_reference", "from_account", "to_account"})
        self.assertEqual(event["type"], "banking.transfer.success")
        self.assertEqual(event["operation"], "TRANSFER")
        self.assertEqual(event["amount"], "300.00")
        self.assertEqual(event["reference"], f"TXN-{out_record.pk:06d}")
        self.assertEqual(event["related_reference"], f"TXN-{in_record.pk:06d}")
        self.assertEqual((event["from_account"], event["to_account"]), ("****1001", "****2002"))
        self.assertEqual(event["message"], "Transfer of 300.00 from ****1001 to ****2002 completed.")
        self.assert_safe_payload(event)

    def test_every_event_gets_a_unique_id(self):
        with CaptureEvents() as captured:
            for _ in range(3):
                services.deposit(self.alice.id, Decimal("1.00"))
        self.assertEqual(len({event["event_id"] for event in captured.events}), 3)

    def test_mask_account_number(self):
        self.assertEqual(notifications.mask_account_number("ACC001"), "****C001")
        self.assertEqual(notifications.mask_account_number("1234"), "****")
        self.assertEqual(notifications.mask_account_number("12"), "****")

    # --- commit timing and rollbacks ---

    def test_no_event_before_the_outer_transaction_commits(self):
        with CaptureEvents() as captured:
            with transaction.atomic():
                services.deposit(self.alice.id, Decimal("10.00"))
                self.assertEqual(captured.events, [])  # inner atomic finished, but NOT committed yet
            self.assertEqual(len(captured.events), 1)  # now committed

    def test_no_event_when_outer_transaction_rolls_back(self):
        with CaptureEvents() as captured:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    services.transfer(self.alice.id, self.bob.id, Decimal("300.00"))
                    raise RuntimeError("caller fails after the transfer")
        self.assertEqual(captured.events, [])
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.balance, Decimal("1000.00"))

    def test_no_event_when_transfer_fails_half_way(self):
        original = Transaction.objects.create
        with CaptureEvents() as captured, \
                mock.patch.object(Transaction.objects, "create", side_effect=fail_on_call(original, 2)):
            with self.assertRaises(RuntimeError):
                services.transfer(self.alice.id, self.bob.id, Decimal("300.00"))
        self.assertEqual(captured.events, [])
        self.assertEqual(Transaction.objects.count(), 0)

    # --- failures never publish success ---

    def test_no_event_for_failed_operations(self):
        with CaptureEvents() as captured:
            with self.assertRaises(InsufficientBalanceError):
                services.withdraw(self.alice.id, Decimal("5000.00"))
            with self.assertRaises(InsufficientBalanceError):
                services.transfer(self.bob.id, self.alice.id, Decimal("5000.00"))
            for bad in (Decimal("0"), Decimal("-5"), Decimal("1.001")):
                with self.assertRaises(InvalidAmountError):
                    services.deposit(self.alice.id, bad)
            with self.assertRaises(AccountNotFoundError):
                services.deposit(999999, Decimal("1.00"))
            with self.assertRaises(SameAccountTransferError):
                services.transfer(self.alice.id, self.alice.id, Decimal("1.00"))
            with self.assertRaises(IdempotencyConflictError):
                services.deposit(self.alice.id, Decimal("1.00"), idempotency_key="k-conflict")
                services.deposit(self.alice.id, Decimal("2.00"), idempotency_key="k-conflict")
        # Only the first (successful) deposit with key k-conflict published.
        self.assertEqual([event["amount"] for event in captured.events], ["1.00"])

    # --- idempotency ---

    def test_sequential_replays_publish_only_once(self):
        with CaptureEvents() as captured:
            for _ in range(3):
                services.transfer(self.alice.id, self.bob.id, Decimal("300.00"), idempotency_key="seq-1")
                services.deposit(self.alice.id, Decimal("5.00"), idempotency_key="seq-2")
                services.withdraw(self.alice.id, Decimal("7.00"), idempotency_key="seq-3")
        self.assertEqual(sorted(event["operation"] for event in captured.events), ["DEPOSIT", "TRANSFER", "WITHDRAWAL"])

    def test_ten_concurrent_same_key_transfers_publish_once(self):
        barrier = threading.Barrier(10, timeout=10)

        def job():
            barrier.wait()
            return services.transfer(self.alice.id, self.bob.id, Decimal("300.00"), idempotency_key="race-1")

        with CaptureEvents() as captured:
            results = run_in_parallel({f"Req{i}": job for i in range(10)})
        self.assertEqual(set(results.values()), {("ok", (Decimal("700.00"), Decimal("800.00")))})
        self.assertEqual(len(captured.events), 1)
        self.assertEqual(Transaction.objects.count(), 2)

    def test_concurrent_different_keys_publish_one_event_each(self):
        barrier = threading.Barrier(5, timeout=10)

        def job_for(i):
            def job():
                barrier.wait()
                return services.deposit(self.alice.id, Decimal("10.00"), idempotency_key=f"multi-{i}")
            return job

        with CaptureEvents() as captured:
            results = run_in_parallel({f"Req{i}": job_for(i) for i in range(5)})
        self.assertTrue(all(outcome == "ok" for outcome, _ in results.values()))
        self.assertEqual(len(captured.events), 5)
        self.assertEqual(len({event["reference"] for event in captured.events}), 5)


class BankingNotificationDeliveryFailureTests(TransactionTestCase):
    """Redis problems must never turn a committed operation into an error."""

    def setUp(self):
        self.account = Account.objects.create(account_number="FAIL1001", name="Failure Test", balance=Decimal("1000.00"))

    def assert_committed_and_logged(self, logs):
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("1100.00"))
        self.assertEqual(Transaction.objects.filter(account=self.account).count(), 1)
        assert_account_reconciles(self, self.account, Decimal("1000.00"))
        output = "\n".join(logs.output)
        self.assertIn("Banking notification delivery failed", output)
        for secret in ("FAIL1001", "Failure Test", "100.00", "redis://"):
            self.assertNotIn(secret, output)

    def test_redis_unreachable_deposit_still_commits(self):
        dead_redis = {"default": {"BACKEND": "channels_redis.core.RedisChannelLayer",
                                  "CONFIG": {"hosts": ["redis://127.0.0.1:6390/0"], "prefix": TEST_CHANNEL_PREFIX}}}
        with override_settings(CHANNEL_LAYERS=dead_redis):
            with self.assertLogs("account.notifications", "WARNING") as logs:
                result = services.deposit(self.account.id, Decimal("100.00"))
        self.assertEqual(result, Decimal("1100.00"))
        self.assert_committed_and_logged(logs)

    def test_group_send_error_does_not_raise(self):
        broken_layer = mock.Mock()
        broken_layer.group_send = mock.AsyncMock(side_effect=ConnectionError("down"))
        with mock.patch.object(notifications, "get_channel_layer", return_value=broken_layer):
            with self.assertLogs("account.notifications", "WARNING") as logs:
                services.deposit(self.account.id, Decimal("100.00"))
        broken_layer.group_send.assert_awaited_once()
        self.assert_committed_and_logged(logs)

    def test_idempotent_retry_after_delivery_failure_does_not_move_money_again(self):
        with mock.patch.object(notifications, "get_channel_layer", side_effect=RuntimeError("down")):
            with self.assertLogs("account.notifications", "WARNING"):
                services.deposit(self.account.id, Decimal("100.00"), idempotency_key="retry-1")
        with CaptureEvents() as captured:
            self.assertEqual(services.deposit(self.account.id, Decimal("100.00"), idempotency_key="retry-1"),
                             Decimal("1100.00"))
        self.assertEqual(captured.events, [])  # replay: no new event, no new money
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("1100.00"))


class BankingNotificationWebSocketTests(WebSocketIsolationMixin, TransactionTestCase):
    """End to end: service -> on_commit -> Redis -> NotificationConsumer -> WebSocket JSON."""

    PATH = "/ws/notifications/"
    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        User = get_user_model()
        self.staff_users = [User.objects.create_user(f"bank_staff{i}", password=None, is_staff=True) for i in range(3)]
        self.customer = User.objects.create_user("bank_customer", password=None, is_staff=False)
        self.alice = Account.objects.create(account_number="WSAC1001", name="WS Alice", balance=Decimal("1000.00"))
        self.bob = Account.objects.create(account_number="WSAC2002", name="WS Bob", balance=Decimal("500.00"))

    def session_key_for(self, user):
        client = self.client_class()
        client.force_login(user)
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    async def connect_as(self, user=None, session_key=None):
        if user is not None:
            session_key = await database_sync_to_async(self.session_key_for)(user)
        headers = list(self.HEADERS)
        if session_key:
            headers.append((b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode()))
        communicator = self.track(WebsocketCommunicator(asgi_application, self.PATH, headers=headers))
        connected, code = await communicator.connect()
        if connected:
            await communicator.receive_json_from()  # connection.established
        return communicator, connected, code, session_key

    async def connected_staff(self, user):
        communicator, connected, _, session_key = await self.connect_as(user)
        self.assertTrue(connected)
        return communicator, session_key

    async def test_staff_client_receives_deposit_withdrawal_and_transfer(self):
        communicator, _ = await self.connected_staff(self.staff_users[0])
        await database_sync_to_async(services.deposit)(self.alice.id, Decimal("250.00"))
        await database_sync_to_async(services.withdraw)(self.alice.id, Decimal("50.00"))
        await database_sync_to_async(services.transfer)(self.alice.id, self.bob.id, Decimal("300.00"))
        received = [await communicator.receive_json_from(timeout=5) for _ in range(3)]
        self.assertEqual([event["type"] for event in received],
                         ["banking.deposit.success", "banking.withdrawal.success", "banking.transfer.success"])
        self.assertEqual([event["amount"] for event in received], ["250.00", "50.00", "300.00"])
        self.assertEqual(received[2]["from_account"], "****1001")
        self.assertTrue(await communicator.receive_nothing(timeout=0.5))  # exactly one per operation
        await communicator.disconnect()

    async def test_multiple_staff_clients_receive_the_same_event(self):
        clients = [(await self.connected_staff(user))[0] for user in self.staff_users]
        await database_sync_to_async(services.deposit)(self.alice.id, Decimal("75.00"))
        received = [await client.receive_json_from(timeout=5) for client in clients]
        self.assertEqual(len({event["event_id"] for event in received}), 1)  # one logical event
        self.assertTrue(all(event["amount"] == "75.00" for event in received))
        for client in clients:
            self.assertTrue(await client.receive_nothing(timeout=0.3))
            await client.disconnect()

    async def test_unauthorized_clients_are_never_subscribed(self):
        staff, _ = await self.connected_staff(self.staff_users[0])
        members_before = await database_sync_to_async(group_size)(NOTIFICATIONS_GROUP)
        _, customer_ok, customer_code, _ = await self.connect_as(self.customer)
        _, anon_ok, anon_code, _ = await self.connect_as()
        _, bad_ok, _, _ = await self.connect_as(session_key="not-a-real-session")
        self.assertEqual((customer_ok, anon_ok, bad_ok), (False, False, False))
        self.assertEqual((customer_code, anon_code), (CLOSE_NOT_ALLOWED, CLOSE_NOT_ALLOWED))
        # Rejected clients never joined the group, so the member count did not change.
        self.assertEqual(await database_sync_to_async(group_size)(NOTIFICATIONS_GROUP), members_before)
        await database_sync_to_async(services.deposit)(self.alice.id, Decimal("1.00"))
        self.assertEqual((await staff.receive_json_from(timeout=5))["amount"], "1.00")
        await staff.disconnect()

    async def test_failed_and_replayed_operations_reach_no_client(self):
        communicator, _ = await self.connected_staff(self.staff_users[0])
        with self.assertRaises(InsufficientBalanceError):
            await database_sync_to_async(services.withdraw)(self.alice.id, Decimal("99999.00"))
        for _ in range(3):
            await database_sync_to_async(services.deposit)(self.alice.id, Decimal("20.00"), idempotency_key="ws-replay")
        self.assertEqual((await communicator.receive_json_from(timeout=5))["amount"], "20.00")
        self.assertTrue(await communicator.receive_nothing(timeout=0.5))
        await communicator.disconnect()

    async def test_concurrent_same_key_transfers_reach_client_once(self):
        communicator, _ = await self.connected_staff(self.staff_users[0])
        barrier = threading.Barrier(5, timeout=10)

        def job():
            barrier.wait()
            return services.transfer(self.alice.id, self.bob.id, Decimal("300.00"), idempotency_key="ws-race")

        results = await database_sync_to_async(run_in_parallel)({f"Req{i}": job for i in range(5)})
        self.assertEqual({outcome for outcome, _ in results.values()}, {"ok"})
        self.assertEqual((await communicator.receive_json_from(timeout=5))["type"], "banking.transfer.success")
        self.assertTrue(await communicator.receive_nothing(timeout=0.5))
        await communicator.disconnect()

    async def test_ping_pong_still_works_after_banking_events(self):
        communicator, _ = await self.connected_staff(self.staff_users[0])
        await database_sync_to_async(services.deposit)(self.alice.id, Decimal("5.00"))
        await communicator.receive_json_from(timeout=5)
        await communicator.send_json_to({"type": "ping"})
        self.assertEqual(await communicator.receive_json_from(), {"type": "pong"})
        await communicator.disconnect()

    async def test_http_still_works(self):
        response = await HttpCommunicator(asgi_application, "GET", "/admin/login/",
                                          headers=[(b"host", b"127.0.0.1")]).get_response()
        self.assertEqual(response["status"], 200)

    # --- authorization is re-checked before every banking event ---

    async def assert_closed_without_event(self, communicator):
        await database_sync_to_async(services.deposit)(self.alice.id, Decimal("9.00"))
        output = await communicator.receive_output(timeout=5)
        self.assertEqual(output, {"type": "websocket.close", "code": CLOSE_NOT_ALLOWED})
        # The money still moved; only delivery to this socket was refused.
        balance = await database_sync_to_async(lambda: Account.objects.get(pk=self.alice.pk).balance)()
        self.assertEqual(balance, Decimal("1009.00"))

    async def test_deleted_session_gets_no_event(self):
        communicator, session_key = await self.connected_staff(self.staff_users[0])
        await database_sync_to_async(lambda: Session.objects.filter(session_key=session_key).delete())()
        await self.assert_closed_without_event(communicator)

    async def test_expired_session_gets_no_event(self):
        communicator, session_key = await self.connected_staff(self.staff_users[0])
        await database_sync_to_async(lambda: Session.objects.filter(session_key=session_key).update(
            expire_date=timezone.now() - timedelta(seconds=1)))()
        await self.assert_closed_without_event(communicator)

    async def test_revoked_staff_gets_no_event(self):
        user = self.staff_users[0]
        communicator, _ = await self.connected_staff(user)
        await database_sync_to_async(lambda: type(user).objects.filter(pk=user.pk).update(is_staff=False))()
        await self.assert_closed_without_event(communicator)

    async def test_deactivated_user_gets_no_event(self):
        user = self.staff_users[0]
        communicator, _ = await self.connected_staff(user)
        await database_sync_to_async(lambda: type(user).objects.filter(pk=user.pk).update(is_active=False))()
        await self.assert_closed_without_event(communicator)

    async def test_deleted_user_gets_no_event(self):
        user = self.staff_users[0]
        communicator, _ = await self.connected_staff(user)
        await database_sync_to_async(lambda: type(user).objects.filter(pk=user.pk).delete())()
        await self.assert_closed_without_event(communicator)

    async def test_password_change_invalidates_socket(self):
        user = self.staff_users[0]
        communicator, _ = await self.connected_staff(user)

        def change_password():
            fresh = type(user).objects.get(pk=user.pk)
            fresh.set_password("a-new-test-password")  # changes the session auth hash
            fresh.save()

        await database_sync_to_async(change_password)()
        await self.assert_closed_without_event(communicator)

    async def test_other_clients_keep_receiving_after_one_is_revoked(self):
        revoked_user, kept_user = self.staff_users[0], self.staff_users[1]
        revoked, _ = await self.connected_staff(revoked_user)
        kept, _ = await self.connected_staff(kept_user)
        await database_sync_to_async(lambda: type(revoked_user).objects.filter(pk=revoked_user.pk).update(is_staff=False))()
        members_before = await database_sync_to_async(group_size)(NOTIFICATIONS_GROUP)
        await self.assert_closed_without_event(revoked)
        # The revoked socket left the group immediately, before closing.
        self.assertEqual(await database_sync_to_async(group_size)(NOTIFICATIONS_GROUP), members_before - 1)
        self.assertEqual((await kept.receive_json_from(timeout=5))["amount"], "9.00")
        await kept.disconnect()


class IdleWebSocketRegressionTests(WebSocketIsolationMixin, TransactionTestCase):
    """
    Regression (found while building Step 12): redis-py 8 reads with a 5 s socket
    timeout and channels_redis waits up to 5 s in BZPOPMIN, so an idle consumer
    could crash with redis TimeoutError. settings.py sets a longer socket_timeout.
    """

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def test_redis_socket_timeout_is_longer_than_the_blocking_wait(self):
        host = settings.CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]
        self.assertGreater(host["socket_timeout"], RedisChannelLayer.brpop_timeout)

    async def test_idle_staff_socket_survives_and_still_receives_events(self):
        user = await database_sync_to_async(get_user_model().objects.create_user)("idle_staff", password=None, is_staff=True)
        account = await database_sync_to_async(Account.objects.create)(account_number="IDLE1001", name="Idle", balance=Decimal("10.00"))

        def session_key():
            client = self.client_class()
            client.force_login(user)
            return client.cookies[settings.SESSION_COOKIE_NAME].value

        headers = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001"),
                   (b"cookie", f"{settings.SESSION_COOKIE_NAME}={await database_sync_to_async(session_key)()}".encode())]
        communicator = self.track(WebsocketCommunicator(asgi_application, "/ws/notifications/", headers=headers))
        self.assertTrue((await communicator.connect())[0])
        await communicator.receive_json_from()
        await asyncio.sleep(RedisChannelLayer.brpop_timeout + 3)  # stay idle longer than one blocking wait
        await communicator.send_json_to({"type": "ping"})
        self.assertEqual(await communicator.receive_json_from(timeout=5), {"type": "pong"})
        await database_sync_to_async(services.deposit)(account.id, Decimal("1.00"))
        self.assertEqual((await communicator.receive_json_from(timeout=5))["type"], "banking.deposit.success")
        await communicator.disconnect()


# ---------------------------------------------------------------------------
# Step 13: older classroom demos must not leak into the normal banking feed
# ---------------------------------------------------------------------------

from io import StringIO

from django.core.management import CommandError, call_command

from .demo_isolation import DEMO_PREFIX_ROOT, demo_prefix


class DemoNotificationIsolationTests(WebSocketIsolationMixin, TransactionTestCase):
    """
    The "normal feed" here is the test run's default prefix (it stands in for
    bankpractice:channels). Each older demo really runs; a subscriber on the
    normal feed must receive NOTHING, while normal service calls still arrive.
    """

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    async def subscribe(self):
        layer = get_channel_layer()
        channel = await layer.new_channel()
        await layer.group_add(NOTIFICATIONS_GROUP, channel)
        return layer, channel

    async def received(self, layer, channel, timeout=1.0):
        messages = []
        while True:
            try:
                messages.append(await asyncio.wait_for(layer.receive(channel), timeout))
            except asyncio.TimeoutError:
                return messages

    async def run_demo_while_listening(self, name):
        layer, channel = await self.subscribe()
        output = StringIO()
        try:
            await database_sync_to_async(call_command)(name, stdout=output)
            messages = await self.received(layer, channel)
        finally:
            await layer.group_discard(NOTIFICATIONS_GROUP, channel)
        return messages, output.getvalue()

    async def assert_demo_isolated(self, name):
        messages, output = await self.run_demo_while_listening(name)
        self.assertEqual(messages, [], f"{name} leaked events into the normal feed")
        self.assertIn(f"Notifications isolated under {DEMO_PREFIX_ROOT}:{name}:", output)
        self.assertIn("Redis keys removed:", output)
        self.assertNotIn("unchanged: False", output)
        # The normal settings (and layer prefix) are restored after the demo.
        self.assertEqual(get_channel_layer().prefix, TEST_CHANNEL_PREFIX)
        return output

    async def test_control_normal_service_events_reach_the_feed(self):
        layer, channel = await self.subscribe()
        account = await database_sync_to_async(Account.objects.create)(account_number="CTRL1001", name="Ctrl", balance=Decimal("1.00"))
        await database_sync_to_async(services.deposit)(account.id, Decimal("2.00"))
        messages = await self.received(layer, channel)
        await layer.group_discard(NOTIFICATIONS_GROUP, channel)
        self.assertEqual([m["event"]["type"] for m in messages], ["banking.deposit.success"])

    async def test_atomic_demo_isolated(self):
        await self.assert_demo_isolated("atomic_demo")

    async def test_race_demo_isolated(self):
        output = await self.assert_demo_isolated("race_demo")
        self.assertIn("Deleted this run's demo data", output)

    async def test_idempotency_demo_isolated(self):
        await self.assert_demo_isolated("idempotency_demo")

    async def test_f_expression_demo_isolated(self):
        await self.assert_demo_isolated("f_expression_demo")

    def test_demo_prefix_is_unique_and_separate_from_the_live_prefix(self):
        first, second = demo_prefix("race_demo"), demo_prefix("race_demo")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("bankpractice:demo:race_demo:"))
        self.assertFalse(first.startswith("bankpractice:channels"))


class PostmanPracticalCommandTests(WebSocketIsolationMixin, TransactionTestCase):
    """The Step 13 helper: real services, events in the feed, cookie never printed, full cleanup."""

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        self.clipboard = {"text": ""}
        module = "account.management.commands.postman_practical"
        patch_copy = mock.patch(f"{module}.copy_to_clipboard", side_effect=lambda text: self.clipboard.update(text=text))
        patch_read = mock.patch(f"{module}.read_clipboard", side_effect=lambda: self.clipboard["text"])
        patch_copy.start(); patch_read.start()
        self.addCleanup(patch_copy.stop); self.addCleanup(patch_read.stop)

    def run_cmd(self, *args):
        output = StringIO()
        call_command("postman_practical", *args, stdout=output)
        return output.getvalue()

    def test_full_practical_flow(self):
        self.run_cmd("setup")
        output = self.run_cmd("cookie")
        session_key = self.clipboard["text"].removeprefix("sessionid=")
        self.assertTrue(Session.objects.filter(session_key=session_key).exists())
        self.assertNotIn(session_key, output)  # the cookie value is never printed

        with CaptureEvents() as captured:
            self.run_cmd("deposit"); self.run_cmd("withdraw"); self.run_cmd("transfer")
            self.run_cmd("fail"); self.run_cmd("rollback"); replay_output = self.run_cmd("replay")
        self.assertEqual([e["operation"] for e in captured.events], ["DEPOSIT", "WITHDRAWAL", "TRANSFER", "DEPOSIT"])
        self.assertIn("Request 2", replay_output)
        a = Account.objects.get(account_number="PMPRACT-A")
        b = Account.objects.get(account_number="PMPRACT-B")
        self.assertEqual((a.balance, b.balance), (Decimal("890.00"), Decimal("800.00")))
        assert_account_reconciles(self, a, Decimal("1000.00"))

        cleanup_output = self.run_cmd("cleanup")
        self.assertIn("Cleared the clipboard", cleanup_output)
        self.assertEqual(self.clipboard["text"], "")
        self.assertFalse(Account.objects.filter(account_number__startswith="PMPRACT-").exists())
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        self.assertFalse(get_user_model().objects.filter(username__startswith="pm-practical-").exists())
        self.assertFalse(IdempotencyRecord.objects.filter(key__startswith="PMPRACT-").exists())

    async def test_cookie_authenticates_staff_and_customer_is_rejected(self):
        await database_sync_to_async(self.run_cmd)("setup")

        async def connect(role):
            await database_sync_to_async(self.run_cmd)("cookie", "--role", role)
            headers = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001"),
                       (b"cookie", self.clipboard["text"].encode())]
            communicator = self.track(WebsocketCommunicator(asgi_application, "/ws/notifications/", headers=headers))
            return communicator, await communicator.connect()

        staff, (staff_ok, _) = await connect("staff")
        _, (customer_ok, customer_code) = await connect("customer")
        self.assertTrue(staff_ok)
        self.assertEqual((customer_ok, customer_code), (False, CLOSE_NOT_ALLOWED))
        await staff.receive_json_from()
        await database_sync_to_async(self.run_cmd)("deposit")
        self.assertEqual((await staff.receive_json_from(timeout=5))["account"], "****CT-A")
        await staff.disconnect()
        await database_sync_to_async(self.run_cmd)("cleanup")

    def test_setup_refuses_to_run_twice_and_existing_data_is_untouched(self):
        Account.objects.create(account_number="ACC001", name="Real", balance=Decimal("10000.00"))
        self.run_cmd("setup")
        with self.assertRaises(CommandError):
            self.run_cmd("setup")
        self.run_cmd("deposit"); self.run_cmd("cleanup")
        self.assertEqual(Account.objects.get(account_number="ACC001").balance, Decimal("10000.00"))
        self.assertEqual(Transaction.objects.count(), 0)


# ---------------------------------------------------------------------------
# Step 14A/14B: dashboard layout, authentication and overview
# ---------------------------------------------------------------------------

from django.test import Client
from django.urls import reverse
from django.utils.html import escape

from . import dashboard

FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]  # tests only: skips slow PBKDF2

DASHBOARD_PAGES = ["bank:overview", "bank:accounts", "bank:deposit", "bank:withdrawal", "bank:transfer",
                   "bank:transactions", "bank:notifications", "bank:labs", "bank:profile", "bank:chat"]


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class DashboardAuthTests(TestCase):

    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user("dash_staff", password="Staff-pass-123", is_staff=True)
        self.customer = User.objects.create_user("dash_customer", password="Cust-pass-123", is_staff=False)
        self.inactive = User.objects.create_user("dash_inactive", password="Inact-pass-123", is_staff=True, is_active=False)

    def test_anonymous_users_are_redirected_to_login_from_every_page(self):
        for name in DASHBOARD_PAGES:
            url = reverse(name)
            response = self.client.get(url)
            self.assertRedirects(response, f"{reverse('bank:login')}?next={url}", fetch_redirect_response=False)

    def test_root_redirects_to_dashboard(self):
        self.assertRedirects(self.client.get("/"), reverse("bank:overview"), fetch_redirect_response=False)

    def test_staff_can_open_every_page_and_navigation_links_resolve(self):
        self.client.force_login(self.staff)
        for name in DASHBOARD_PAGES:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)
        html = self.client.get(reverse("bank:overview")).content.decode()
        for name in DASHBOARD_PAGES + ["admin:index"]:
            self.assertIn(f'href="{reverse(name)}"', html, name)
        self.assertIn(f'action="{reverse("bank:logout")}"', html)

    def test_non_staff_user_gets_403_and_no_financial_data(self):
        Account.objects.create(account_number="SECRET01", name="Hidden", balance=Decimal("777.00"))
        self.client.force_login(self.customer)
        for name in DASHBOARD_PAGES:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 403, name)
            self.assertNotContains(response, "777.00", status_code=403)
            self.assertNotContains(response, "data-ws-path", status_code=403)

    def test_dashboard_pages_are_not_cached(self):
        self.client.force_login(self.staff)
        self.assertIn("no-cache", self.client.get(reverse("bank:overview"))["Cache-Control"])

    def test_login_page_renders_with_csrf_and_without_websocket(self):
        response = self.client.get(reverse("bank:login"))
        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertContains(response, 'autocomplete="current-password"')
        self.assertNotContains(response, "data-ws-path")

    def test_staff_login_success_redirects_to_dashboard(self):
        response = self.client.post(reverse("bank:login"), {"username": "dash_staff", "password": "Staff-pass-123"})
        self.assertRedirects(response, reverse("bank:overview"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("bank:overview")).status_code, 200)

    def test_login_respects_safe_next_and_ignores_external_next(self):
        response = self.client.post(reverse("bank:login") + "?next=/dashboard/profile/",
                                    {"username": "dash_staff", "password": "Staff-pass-123", "next": "/dashboard/profile/"})
        self.assertRedirects(response, reverse("bank:profile"), fetch_redirect_response=False)
        self.client.logout()
        response = self.client.post(reverse("bank:login"),
                                    {"username": "dash_staff", "password": "Staff-pass-123", "next": "https://evil.example.com/"})
        self.assertRedirects(response, reverse("bank:overview"), fetch_redirect_response=False)

    def test_wrong_password_non_staff_and_inactive_cannot_log_in(self):
        for username, password, expected in (("dash_staff", "wrong", "Please enter a correct username"),
                                             ("dash_customer", "Cust-pass-123", "staff accounts only"),
                                             ("dash_inactive", "Inact-pass-123", "Please enter a correct username")):
            response = self.client.post(reverse("bank:login"), {"username": username, "password": password})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, expected)
            self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_enforces_csrf(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(reverse("bank:login"), {"username": "dash_staff", "password": "Staff-pass-123"})
        self.assertEqual(response.status_code, 403)

    def test_logout_is_post_only_and_ends_the_session(self):
        self.client.force_login(self.staff)
        session_key = self.client.session.session_key
        self.assertEqual(self.client.get(reverse("bank:logout")).status_code, 405)
        self.assertTrue(Session.objects.filter(session_key=session_key).exists())  # GET did nothing
        response = self.client.post(reverse("bank:logout"))
        self.assertRedirects(response, reverse("bank:login"), fetch_redirect_response=False)
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        self.assertEqual(self.client.get(reverse("bank:overview")).status_code, 302)

    def test_logout_enforces_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(reverse("bank:logout")).status_code, 403)

    def test_revoked_staff_loses_access_on_next_request(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("bank:overview")).status_code, 200)
        get_user_model().objects.filter(pk=self.staff.pk).update(is_staff=False)
        self.assertEqual(self.client.get(reverse("bank:overview")).status_code, 403)

    def test_deleted_session_redirects_to_login(self):
        self.client.force_login(self.staff)
        Session.objects.filter(session_key=self.client.session.session_key).delete()
        self.assertEqual(self.client.get(reverse("bank:overview")).status_code, 302)

    def test_session_cookie_is_httponly_and_never_in_the_page(self):
        self.client.post(reverse("bank:login"), {"username": "dash_staff", "password": "Staff-pass-123"})
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME]
        self.assertTrue(cookie["httponly"])
        html = self.client.get(reverse("bank:overview")).content.decode()
        self.assertNotIn(cookie.value, html)


class DashboardOverviewTests(TestCase):

    def setUp(self):
        self.staff = get_user_model().objects.create_user("overview_staff", password=None, is_staff=True)
        self.client.force_login(self.staff)

    def test_empty_database_shows_zero_totals_and_empty_state(self):
        summary = dashboard.financial_summary()
        self.assertEqual(summary["total_balance"], Decimal("0.00"))
        self.assertEqual((summary["account_count"], summary["deposits"]["count"], summary["transfers"]["count"]), (0, 0, 0))
        response = self.client.get(reverse("bank:overview"))
        self.assertContains(response, "No transactions yet")
        self.assertContains(response, "Welcome back, overview_staff")

    def test_summary_is_calculated_from_real_service_results(self):
        a = Account.objects.create(account_number="SUM-A", name="Sum A", balance=Decimal("1000.00"))
        b = Account.objects.create(account_number="SUM-B", name="Sum B", balance=Decimal("500.00"))
        services.deposit(a.id, Decimal("200.00"))
        services.deposit(b.id, Decimal("50.25"))
        services.withdraw(a.id, Decimal("100.00"))
        services.transfer(a.id, b.id, Decimal("300.00"))
        services.transfer(b.id, a.id, Decimal("25.00"))
        summary = dashboard.financial_summary()
        self.assertEqual(summary["total_balance"], Decimal("1650.25"))  # 1500 + 250.25 - 100 (transfers net 0)
        self.assertEqual(summary["account_count"], 2)
        self.assertEqual(summary["deposits"], {"count": 2, "amount": Decimal("250.25")})
        self.assertEqual(summary["withdrawals"], {"count": 1, "amount": Decimal("100.00")})
        # 4 TRANSFER rows exist, but only 2 logical transfers
        self.assertEqual(Transaction.objects.filter(transaction_type__startswith="TRANSFER").count(), 4)
        self.assertEqual(summary["transfers"], {"count": 2, "amount": Decimal("325.00")})

        html = self.client.get(reverse("bank:overview")).content.decode()
        self.assertIn("1,650.25", html)
        self.assertIn("2 transfers · each counted once", html)
        self.assertIn("250.25", html)

    def test_recent_transactions_use_real_references_newest_first(self):
        a = Account.objects.create(account_number="REC-A", name="Recent", balance=Decimal("100.00"))
        first = services.deposit(a.id, Decimal("1.00")) and Transaction.objects.latest("pk")
        services.withdraw(a.id, Decimal("2.00"))
        latest = Transaction.objects.latest("pk")
        rows = dashboard.recent_transactions()
        self.assertEqual([r["reference"] for r in rows], [f"TXN-{latest.pk:06d}", f"TXN-{first.pk:06d}"])
        self.assertEqual(rows[0]["type_label"], "Withdrawal")
        self.assertEqual(rows[0]["balance_after"], Decimal("99.00"))
        response = self.client.get(reverse("bank:overview"))
        self.assertContains(response, f"TXN-{latest.pk:06d}")
        self.assertNotContains(response, "No transactions yet")

    def test_recent_transactions_are_limited(self):
        a = Account.objects.create(account_number="LIM-A", name="Limit", balance=Decimal("100.00"))
        for _ in range(12):
            services.deposit(a.id, Decimal("1.00"))
        self.assertEqual(len(dashboard.recent_transactions()), 8)

    def test_overview_page_reads_but_never_changes_data(self):
        a = Account.objects.create(account_number="RO-A", name="Read only", balance=Decimal("10000.00"))
        with CaptureQueriesContext(connection) as queries:
            self.client.get(reverse("bank:overview"))
        writes = [q["sql"] for q in queries.captured_queries
                  if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                  and "django_session" not in q["sql"]]
        self.assertEqual(writes, [])
        a.refresh_from_db()
        self.assertEqual(a.balance, Decimal("10000.00"))

    def test_websocket_client_is_wired_into_the_page(self):
        response = self.client.get(reverse("bank:overview"))
        self.assertContains(response, 'data-ws-path="/ws/notifications/"')
        self.assertContains(response, "/static/bank/js/app.js")
        self.assertContains(response, "data-live-list")
        self.assertContains(response, "not a permanent history")

    def test_labs_overview_lists_six_labs(self):
        response = self.client.get(reverse("bank:overview"))
        for lab in dashboard.LABS:
            self.assertContains(response, escape(lab["title"]))
        self.assertEqual(len(dashboard.LABS), 6)

    def test_money_filter(self):
        from .templatetags.bank_extras import money
        self.assertEqual(money(Decimal("1234567.5")), "1,234,567.50")
        self.assertEqual(money(0), "0.00")
        self.assertEqual(money("not-a-number"), "not-a-number")

    def test_static_assets_exist(self):
        from django.contrib.staticfiles import finders
        self.assertIsNotNone(finders.find("bank/css/app.css"))
        self.assertIsNotNone(finders.find("bank/js/app.js"))


# ---------------------------------------------------------------------------
# Single Room Chat practical - Step 1: backend and WebSocket
# ---------------------------------------------------------------------------

from .chat_consumers import CHAT_GROUP, MAX_CHAT_LENGTH, MAX_FRAME_LENGTH


@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class ChatConsumerTests(WebSocketIsolationMixin, TransactionTestCase):
    """The real ASGI app (origin check + session auth + routing) with the isolated Redis test prefix."""

    CHAT = "/ws/chat/"
    NOTIFY = "/ws/notifications/"
    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user("chat_alice", password=None, is_staff=True)
        self.bob = User.objects.create_user("chat_bob", password=None, is_staff=True)
        self.carol = User.objects.create_user("chat_carol", password=None, is_staff=True)
        self.customer = User.objects.create_user("chat_customer", password=None, is_staff=False)
        self.inactive = User.objects.create_user("chat_inactive", password=None, is_staff=True, is_active=False)

    def session_key_for(self, user):
        client = self.client_class()
        client.force_login(user)
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    async def open(self, user=None, path=CHAT, origin=b"http://127.0.0.1:8001", cookie=None):
        headers = [(b"host", b"127.0.0.1:8001")]
        if origin is not None:
            headers.append((b"origin", origin))
        if user is not None:
            cookie = await database_sync_to_async(self.session_key_for)(user)
        if cookie is not None:
            headers.append((b"cookie", f"{settings.SESSION_COOKIE_NAME}={cookie}".encode()))
        communicator = self.track(WebsocketCommunicator(asgi_application, path, headers=headers))
        connected, code = await communicator.connect()
        return communicator, connected, code, cookie

    async def join(self, user):
        communicator, connected, _, session_key = await self.open(user)
        self.assertTrue(connected)
        welcome = await communicator.receive_json_from()
        self.assertEqual(welcome["type"], "connection.established")
        return communicator, session_key

    async def say(self, communicator, text):
        await communicator.send_json_to({"type": "chat.message", "message": text})

    async def expect_error(self, communicator, contains):
        reply = await communicator.receive_json_from(timeout=3)
        self.assertEqual(reply["type"], "error")
        self.assertIn(contains, reply["message"])

    # --- connections ---------------------------------------------------

    async def test_staff_connects_and_gets_confirmation(self):
        communicator, connected, _, _ = await self.open(self.alice)
        self.assertTrue(connected)
        self.assertEqual(await communicator.receive_json_from(), {
            "type": "connection.established", "room": "single_room_chat",
            "username": "chat_alice", "message": "Connected to the single room chat"})
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 1)
        await communicator.disconnect()

    async def test_unauthorized_connections_are_rejected(self):
        for kwargs in ({}, {"cookie": "not-a-real-session"}, {"user": self.customer}, {"user": self.inactive},
                       {"user": self.alice, "origin": b"http://evil.example.com"}, {"user": self.alice, "origin": None}):
            communicator, connected, _, _ = await self.open(**kwargs)
            self.assertFalse(connected, kwargs)
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 0)

    async def test_disconnect_removes_member_from_group(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 2)
        await a.disconnect()
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 1)
        await b.disconnect()
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 0)

    # --- broadcasting ----------------------------------------------------

    async def test_message_is_broadcast_to_all_members_including_sender(self):
        clients = [(await self.join(user))[0] for user in (self.alice, self.bob, self.carol)]
        before = timezone.now()
        await self.say(clients[1], "Hello everyone!")
        received = [await client.receive_json_from(timeout=3) for client in clients]
        after = timezone.now()
        self.assertEqual(len({json.dumps(m, sort_keys=True) for m in received}), 1)  # identical everywhere
        message = received[0]
        self.assertEqual(set(message), {"type", "message_id", "sender", "message", "timestamp"})
        self.assertEqual((message["type"], message["sender"], message["message"]),
                         ("chat.message", "chat_bob", "Hello everyone!"))
        self.assertEqual(str(_uuid_module.UUID(message["message_id"])), message["message_id"])
        sent_at = datetime.fromisoformat(message["timestamp"])
        self.assertEqual(sent_at.utcoffset(), timedelta(0))  # UTC
        self.assertTrue(before <= sent_at <= after)
        for client in clients:
            self.assertTrue(await client.receive_nothing(timeout=0.3))
            await client.disconnect()

    async def test_message_ids_are_unique_and_order_is_kept(self):
        a, _ = await self.join(self.alice)
        for i in range(5):
            await self.say(a, f"message {i}")
        received = [await a.receive_json_from(timeout=3) for _ in range(5)]
        self.assertEqual([m["message"] for m in received], [f"message {i}" for i in range(5)])
        self.assertEqual(len({m["message_id"] for m in received}), 5)
        stamps = [datetime.fromisoformat(m["timestamp"]) for m in received]
        self.assertEqual(stamps, sorted(stamps))
        await a.disconnect()

    async def test_text_is_trimmed_and_kept_as_plain_text(self):
        a, _ = await self.join(self.alice)
        await self.say(a, "   <b>not html</b> & \"quotes\"\nline two   ")
        self.assertEqual((await a.receive_json_from(timeout=3))["message"], "<b>not html</b> & \"quotes\"\nline two")
        await self.say(a, "x" * MAX_CHAT_LENGTH)  # exactly at the limit is accepted
        self.assertEqual(len((await a.receive_json_from(timeout=3))["message"]), MAX_CHAT_LENGTH)
        await a.disconnect()

    # --- identity and forgery -------------------------------------------

    async def test_client_cannot_choose_the_sender_or_message_fields(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        for forged in ({"type": "chat.message", "message": "hi", "sender": "chat_bob"},
                       {"type": "chat.message", "message": "hi", "username": "rajkumar"},
                       {"type": "chat.message", "message": "hi", "message_id": "x", "timestamp": "2000-01-01"}):
            await a.send_json_to(forged)
            await self.expect_error(a, "Unexpected field")
        self.assertTrue(await b.receive_nothing(timeout=0.5))  # nothing was broadcast
        await a.disconnect(); await b.disconnect()

    async def test_client_cannot_send_server_event_types(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        for forged_type in ("chat.broadcast", "connection.established", "banking.event", "lab.test_event", "pong", "CHAT.MESSAGE"):
            await a.send_json_to({"type": forged_type, "message": "forged", "payload": {"sender": "chat_bob"}})
            await self.expect_error(a, "Unsupported message type")
        self.assertTrue(await b.receive_nothing(timeout=0.5))
        await a.disconnect(); await b.disconnect()

    async def test_sender_name_comes_from_the_database_at_send_time(self):
        a, _ = await self.join(self.alice)
        await database_sync_to_async(lambda: get_user_model().objects.filter(pk=self.alice.pk).update(username="chat_alice_renamed"))()
        await self.say(a, "after rename")
        self.assertEqual((await a.receive_json_from(timeout=3))["sender"], "chat_alice_renamed")
        await a.disconnect()

    # --- validation --------------------------------------------------------

    async def test_invalid_input_gets_clear_errors_and_the_socket_survives(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        cases = [
            ("hello", "not valid JSON"),
            ('{"type": "chat.message", "message": "hi"', "not valid JSON"),
            ("", "not valid JSON"),
            ("[1, 2]", "must be a JSON object"),
            ("null", "must be a JSON object"),
            ("{}", "Unsupported message type"),
            ('{"type": "chat.message"}', "must be a text string"),
            ('{"type": "chat.message", "message": 123}', "must be a text string"),
            ('{"type": "chat.message", "message": null}', "must be a text string"),
            ('{"type": "chat.message", "message": ["hi"]}', "must be a text string"),
            ('{"type": "chat.message", "message": {"text": "hi"}}', "must be a text string"),
            ('{"type": "chat.message", "message": ""}', "cannot be empty"),
            ('{"type": "chat.message", "message": "   \\n\\t  "}', "cannot be empty"),
            (json.dumps({"type": "chat.message", "message": "x" * (MAX_CHAT_LENGTH + 1)}), "too long"),
            (json.dumps({"type": "chat.message", "message": "bell\u0007"}), "control characters"),
            ("x" * (MAX_FRAME_LENGTH + 1), "Frame too large"),
        ]
        for raw, expected in cases:
            # send_input: the test harness refuses empty text via send_to(), a real client does not
            await a.send_input({"type": "websocket.receive", "text": raw})
            await self.expect_error(a, expected)
        await a.send_to(bytes_data=b"\x00\x01binary")
        await self.expect_error(a, "Only text")
        self.assertTrue(await b.receive_nothing(timeout=0.5))  # nothing invalid was broadcast
        # The connection still works afterwards.
        await a.send_json_to({"type": "ping"})
        self.assertEqual(await a.receive_json_from(timeout=3), {"type": "pong"})
        await self.say(a, "still here")
        self.assertEqual((await b.receive_json_from(timeout=3))["message"], "still here")
        await a.disconnect(); await b.disconnect()

    def test_clean_chat_text_unit(self):
        from .chat_consumers import ChatValidationError, clean_chat_text
        self.assertEqual(clean_chat_text("  hi \n"), "hi")
        self.assertEqual(clean_chat_text("tab\there\nnewline"), "tab\there\nnewline")
        for bad in (None, 5, True, [], {}, "", "   ", "x" * 1001, "nul\x00"):
            with self.assertRaises(ChatValidationError):
                clean_chat_text(bad)

    # --- authorization is re-checked before sending and delivering -------

    async def assert_sender_rejected(self, communicator, other):
        await self.say(communicator, "should not be sent")
        self.assertEqual(await communicator.receive_output(timeout=3), {"type": "websocket.close", "code": CLOSE_NOT_ALLOWED})
        self.assertTrue(await other.receive_nothing(timeout=0.5))

    async def test_deleted_session_cannot_send(self):
        a, session_key = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        await database_sync_to_async(lambda: Session.objects.filter(session_key=session_key).delete())()
        await self.assert_sender_rejected(a, b)
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 1)  # left the group at once
        await b.disconnect()

    async def test_revoked_staff_cannot_send(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        await database_sync_to_async(lambda: get_user_model().objects.filter(pk=self.alice.pk).update(is_staff=False))()
        await self.assert_sender_rejected(a, b)
        await b.disconnect()

    async def test_deleted_user_cannot_send(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        await database_sync_to_async(lambda: get_user_model().objects.filter(pk=self.alice.pk).delete())()
        await self.assert_sender_rejected(a, b)
        await b.disconnect()

    async def test_revoked_recipient_is_closed_instead_of_receiving(self):
        a, _ = await self.join(self.alice)
        b, b_session = await self.join(self.bob)
        c, _ = await self.join(self.carol)

        def change_bob_password():
            bob = get_user_model().objects.get(pk=self.bob.pk)
            bob.set_password("a-new-test-password"); bob.save()

        await database_sync_to_async(change_bob_password)()
        await self.say(a, "only for allowed members")
        self.assertEqual(await b.receive_output(timeout=3), {"type": "websocket.close", "code": CLOSE_NOT_ALLOWED})
        self.assertEqual((await a.receive_json_from(timeout=3))["message"], "only for allowed members")
        self.assertEqual((await c.receive_json_from(timeout=3))["message"], "only for allowed members")
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 2)
        await a.disconnect(); await c.disconnect()

    async def test_expired_session_cannot_send(self):
        a, session_key = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        await database_sync_to_async(lambda: Session.objects.filter(session_key=session_key).update(
            expire_date=timezone.now() - timedelta(seconds=1)))()
        await self.assert_sender_rejected(a, b)
        await b.disconnect()

    # --- isolation from the banking notification feed --------------------

    async def test_chat_and_banking_notifications_are_isolated(self):
        self.assertNotEqual(CHAT_GROUP, NOTIFICATIONS_GROUP)
        chat, _ = await self.join(self.alice)
        notify, connected, _, _ = await self.open(self.bob, path=self.NOTIFY)
        self.assertTrue(connected)
        await notify.receive_json_from()
        self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 1)
        self.assertEqual(await database_sync_to_async(group_size)(NOTIFICATIONS_GROUP), 1)

        await self.say(chat, "chat only")  # chat -> not on the banking feed
        self.assertEqual((await chat.receive_json_from(timeout=3))["message"], "chat only")
        self.assertTrue(await notify.receive_nothing(timeout=0.5))

        account = await database_sync_to_async(Account.objects.create)(account_number="CHATISO1", name="Iso", balance=Decimal("10.00"))
        await database_sync_to_async(services.deposit)(account.id, Decimal("1.00"))  # banking -> not in chat
        self.assertEqual((await notify.receive_json_from(timeout=3))["type"], "banking.deposit.success")
        self.assertTrue(await chat.receive_nothing(timeout=0.5))

        await notify.send_json_to({"type": "chat.message", "message": "wrong endpoint"})  # the banking feed has no chat
        self.assertEqual((await notify.receive_json_from(timeout=3))["type"], "error")
        self.assertTrue(await chat.receive_nothing(timeout=0.5))
        await chat.disconnect(); await notify.disconnect()

    async def test_ping_pong(self):
        a, _ = await self.join(self.alice)
        for _ in range(3):
            await a.send_json_to({"type": "ping"})
            self.assertEqual(await a.receive_json_from(), {"type": "pong"})
        await a.disconnect()


from django.contrib.auth import SESSION_KEY as SESSION_KEY_NAME


class PostmanPracticalChatRoleTests(TransactionTestCase):

    def test_staff2_cookie_is_a_second_staff_user_and_is_cleaned_up(self):
        clipboard = {}
        module = "account.management.commands.postman_practical"
        with mock.patch(f"{module}.copy_to_clipboard", side_effect=lambda text: clipboard.update(text=text)), \
                mock.patch(f"{module}.read_clipboard", side_effect=lambda: clipboard.get("text", "")):
            call_command("postman_practical", "setup", stdout=StringIO())
            output = StringIO()
            call_command("postman_practical", "cookie", "--role", "staff2", stdout=output)
            session_key = clipboard["text"].removeprefix("sessionid=")
            self.assertNotIn(session_key, output.getvalue())
            user_id = Session.objects.get(session_key=session_key).get_decoded()[SESSION_KEY_NAME]
            user = get_user_model().objects.get(pk=user_id)
            self.assertEqual((user.username, user.is_staff), ("pm-practical-staff2", True))
            call_command("postman_practical", "cleanup", stdout=StringIO())
        self.assertFalse(get_user_model().objects.filter(username__startswith="pm-practical-").exists())
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())


# ---------------------------------------------------------------------------
# Single Room Chat practical - Step 2: PostgreSQL message persistence
# ---------------------------------------------------------------------------

from django.db import DataError, DatabaseError

from .models import ChatMessage


class ChatSocketHelpers:
    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    def session_key_for(self, user):
        client = self.client_class()
        client.force_login(user)
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    async def join(self, user, path="/ws/chat/"):
        session_key = await database_sync_to_async(self.session_key_for)(user)
        headers = self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode())]
        communicator = self.track(WebsocketCommunicator(asgi_application, path, headers=headers))
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        await communicator.receive_json_from()  # connection.established
        return communicator, session_key

    async def say(self, communicator, text):
        await communicator.send_json_to({"type": "chat.message", "message": text})

    def history(self, user, **params):
        client = self.client_class()
        client.force_login(user)
        return client.get(reverse("bank:chat_history"), params)


def chat_count():
    return ChatMessage.objects.count()


@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class ChatPersistenceTests(WebSocketIsolationMixin, ChatSocketHelpers, TransactionTestCase):

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user("persist_alice", password=None, is_staff=True, email="alice@private.example")
        self.bob = User.objects.create_user("persist_bob", password=None, is_staff=True)
        self.carol = User.objects.create_user("persist_carol", password=None, is_staff=True)

    async def test_valid_message_is_saved_with_the_same_id_and_timestamp(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        await self.say(a, "  Saved to PostgreSQL  ")
        sent = await b.receive_json_from(timeout=3)
        self.assertEqual(await a.receive_json_from(timeout=3), sent)
        record = await database_sync_to_async(ChatMessage.objects.select_related("sender").get)(message_id=sent["message_id"])
        self.assertEqual((record.content, record.sender_username, record.sender_id),
                         ("Saved to PostgreSQL", "persist_alice", self.alice.pk))
        self.assertEqual(record.created_at.isoformat(), sent["timestamp"])
        self.assertEqual(set(sent), {"type", "message_id", "sender", "message", "timestamp"})  # format unchanged
        history = await database_sync_to_async(self.history)(self.bob)
        self.assertEqual(history.json()["messages"], [sent])  # identical in history
        await a.disconnect(); await b.disconnect()

    async def test_invalid_messages_are_never_saved(self):
        a, _ = await self.join(self.alice)
        for raw in ("hello", "[1]", "{}", '{"type": "chat.message"}', '{"type": "chat.message", "message": "   "}',
                    '{"type": "chat.message", "message": 5}', json.dumps({"type": "chat.message", "message": "x" * 1001}),
                    '{"type": "chat.message", "message": "hi", "sender": "persist_bob"}',
                    '{"type": "chat.broadcast", "payload": {"message": "forged"}}', "x" * 5000):
            await a.send_input({"type": "websocket.receive", "text": raw})
            self.assertEqual((await a.receive_json_from(timeout=3))["type"], "error")
        await a.send_to(bytes_data=b"binary")
        self.assertEqual((await a.receive_json_from(timeout=3))["type"], "error")
        self.assertEqual(await database_sync_to_async(chat_count)(), 0)
        await a.disconnect()

    async def test_unauthorized_sender_saves_nothing(self):
        for revoke in ("session", "staff", "delete"):
            await database_sync_to_async(ChatMessage.objects.all().delete)()
            user = await database_sync_to_async(get_user_model().objects.create_user)(f"revoked_{revoke}", password=None, is_staff=True)
            a, session_key = await self.join(user)
            b, _ = await self.join(self.bob)
            if revoke == "session":
                await database_sync_to_async(lambda: Session.objects.filter(session_key=session_key).delete())()
            elif revoke == "staff":
                await database_sync_to_async(lambda: get_user_model().objects.filter(pk=user.pk).update(is_staff=False))()
            else:
                await database_sync_to_async(lambda: get_user_model().objects.filter(pk=user.pk).delete())()
            await self.say(a, "must not be saved")
            self.assertEqual(await a.receive_output(timeout=3), {"type": "websocket.close", "code": CLOSE_NOT_ALLOWED}, revoke)
            self.assertTrue(await b.receive_nothing(timeout=0.4))
            self.assertEqual(await database_sync_to_async(chat_count)(), 0, revoke)
            await b.disconnect()

    async def test_concurrent_senders_every_message_saved_once_and_delivered_to_all(self):
        clients = [(await self.join(user))[0] for user in (self.alice, self.bob, self.carol)]
        await asyncio.gather(*[self.say(client, f"{n} from client {i}")
                               for i, client in enumerate(clients) for n in range(5)])
        received = [[await client.receive_json_from(timeout=5) for _ in range(15)] for client in clients]
        ids_per_client = [{m["message_id"] for m in messages} for messages in received]
        self.assertTrue(all(len(ids) == 15 for ids in ids_per_client))
        self.assertEqual(ids_per_client[0], ids_per_client[1]); self.assertEqual(ids_per_client[1], ids_per_client[2])
        stored = await database_sync_to_async(lambda: {str(m) for m in ChatMessage.objects.values_list("message_id", flat=True)})()
        self.assertEqual(stored, ids_per_client[0])
        senders = await database_sync_to_async(lambda: sorted(ChatMessage.objects.values_list("sender_username", flat=True)))()
        self.assertEqual(senders, sorted(["persist_alice"] * 5 + ["persist_bob"] * 5 + ["persist_carol"] * 5))
        for client in clients:
            self.assertTrue(await client.receive_nothing(timeout=0.3))
            await client.disconnect()

    async def test_history_survives_disconnect_and_is_not_pushed_on_connect(self):
        a, _ = await self.join(self.alice)
        sent = []
        for text in ("one", "two", "three"):
            await self.say(a, text)
            sent.append(await a.receive_json_from(timeout=3))
        await a.disconnect()
        again, _ = await self.join(self.alice)  # reconnect: only connection.established, no history push
        self.assertTrue(await again.receive_nothing(timeout=0.5))
        self.assertEqual(await database_sync_to_async(chat_count)(), 3)
        history = (await database_sync_to_async(self.history)(self.alice)).json()
        self.assertEqual(history["messages"], sent)
        await again.disconnect()

    async def test_database_failure_means_no_broadcast(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        with mock.patch.object(ChatMessage.objects, "create", side_effect=DatabaseError("database is down")):
            with self.assertLogs("account.chat_consumers", "WARNING") as logs:
                await self.say(a, "secret words that fail")
                reply = await a.receive_json_from(timeout=3)
        self.assertEqual(reply, {"type": "error", "message": "Message could not be saved. It was not sent; please try again."})
        self.assertTrue(await b.receive_nothing(timeout=0.5))
        self.assertEqual(await database_sync_to_async(chat_count)(), 0)
        self.assertNotIn("secret words", "\n".join(logs.output))
        await self.say(a, "works again")  # the connection survives
        self.assertEqual((await b.receive_json_from(timeout=3))["message"], "works again")
        await a.disconnect(); await b.disconnect()

    async def test_redis_failure_after_save_keeps_the_message_and_says_so(self):
        a, _ = await self.join(self.alice)
        b, _ = await self.join(self.bob)
        layer = get_channel_layer()
        with mock.patch.object(layer, "group_send", mock.AsyncMock(side_effect=ConnectionError("redis down"))):
            with self.assertLogs("account.chat_consumers", "WARNING"):
                await self.say(a, "saved but not delivered")
                reply = await a.receive_json_from(timeout=3)
        self.assertEqual(reply["type"], "error")
        self.assertIn("Message saved, but live delivery failed", reply["message"])
        self.assertTrue(await b.receive_nothing(timeout=0.5))
        record = await database_sync_to_async(ChatMessage.objects.get)(message_id=reply["message_id"])
        self.assertEqual(record.content, "saved but not delivered")  # NOT rolled back
        history = (await database_sync_to_async(self.history)(self.bob)).json()
        self.assertEqual([m["message"] for m in history["messages"]], ["saved but not delivered"])
        await a.disconnect(); await b.disconnect()

    async def test_sender_rename_and_deletion_keep_history(self):
        a, _ = await self.join(self.alice)
        await self.say(a, "before rename"); await a.receive_json_from(timeout=3)
        await database_sync_to_async(lambda: get_user_model().objects.filter(pk=self.alice.pk).update(username="persist_alice_v2"))()
        await self.say(a, "after rename"); await a.receive_json_from(timeout=3)
        await a.disconnect()
        await database_sync_to_async(lambda: get_user_model().objects.filter(pk=self.alice.pk).delete())()
        rows = await database_sync_to_async(lambda: list(ChatMessage.objects.values_list("content", "sender_username", "sender_id")))()
        self.assertEqual(rows, [("before rename", "persist_alice", None), ("after rename", "persist_alice_v2", None)])
        history = (await database_sync_to_async(self.history)(self.bob)).json()
        self.assertEqual([(m["sender"], m["message"]) for m in history["messages"]],
                         [("persist_alice", "before rename"), ("persist_alice_v2", "after rename")])

    async def test_chat_persistence_is_isolated_from_banking(self):
        acc1 = await database_sync_to_async(Account.objects.create)(account_number="ACC001", name="Real", balance=Decimal("10000.00"))
        acc2 = await database_sync_to_async(Account.objects.create)(account_number="ACC002", name="Real 2", balance=Decimal("5000.00"))
        chat, _ = await self.join(self.alice)
        notify, _ = await self.join(self.bob, path="/ws/notifications/")
        for text in ("deposit 1000 into ACC001", '{"type": "banking.event"}'):
            await self.say(chat, text); await chat.receive_json_from(timeout=3)
        self.assertTrue(await notify.receive_nothing(timeout=0.5))
        temp = await database_sync_to_async(Account.objects.create)(account_number="CHATBANK1", name="Temp", balance=Decimal("1.00"))
        await database_sync_to_async(services.deposit)(temp.id, Decimal("1.00"))
        self.assertEqual((await notify.receive_json_from(timeout=3))["type"], "banking.deposit.success")
        self.assertTrue(await chat.receive_nothing(timeout=0.5))
        self.assertEqual(await database_sync_to_async(chat_count)(), 2)  # the deposit created no chat row
        balances = await database_sync_to_async(lambda: dict(Account.objects.filter(pk__in=[acc1.pk, acc2.pk]).values_list("account_number", "balance")))()
        self.assertEqual(balances, {"ACC001": Decimal("10000.00"), "ACC002": Decimal("5000.00")})
        txn_accounts = await database_sync_to_async(lambda: set(Transaction.objects.values_list("account_id", flat=True)))()
        self.assertEqual(txn_accounts, {temp.pk})  # chat activity created no banking records
        await chat.disconnect(); await notify.disconnect()


class ChatHistoryApiTests(ChatSocketHelpers, TestCase):

    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user("hist_staff", password=None, is_staff=True, email="staff@private.example")
        self.customer = User.objects.create_user("hist_customer", password=None, is_staff=False)
        self.inactive = User.objects.create_user("hist_inactive", password=None, is_staff=True, is_active=False)
        self.url = reverse("bank:chat_history")

    def make_messages(self, n, same_time=False):
        base = timezone.now() - timedelta(hours=1)
        return [ChatMessage.objects.create(sender=self.staff, sender_username="hist_staff", content=f"message {i}",
                                           created_at=base if same_time else base + timedelta(seconds=i))
                for i in range(n)]

    def test_access_rules(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertEqual(self.history(self.customer).status_code, 403)
        self.assertEqual(self.history(self.inactive).status_code, 401)  # inactive users are not authenticated
        self.assertEqual(self.history(self.staff).status_code, 200)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_empty_history(self):
        self.assertEqual(self.history(self.staff).json(),
                         {"messages": [], "count": 0, "limit": 50, "has_more": False, "next_before": None})

    def test_default_page_is_latest_50_oldest_first_and_cursor_pages_back(self):
        made = self.make_messages(60)
        first = self.history(self.staff).json()
        self.assertEqual(first["count"], 50)
        self.assertEqual([m["message"] for m in first["messages"]], [f"message {i}" for i in range(10, 60)])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_before"], str(made[10].message_id))
        second = self.history(self.staff, before=first["next_before"]).json()
        self.assertEqual([m["message"] for m in second["messages"]], [f"message {i}" for i in range(10)])
        self.assertEqual((second["has_more"], second["next_before"]), (False, None))

    def test_small_pages_walk_the_whole_history_without_gaps_or_duplicates(self):
        made = self.make_messages(23)
        seen, before = [], None
        while True:
            params = {"limit": 5, **({"before": before} if before else {})}
            page = self.history(self.staff, **params).json()
            seen = [m["message_id"] for m in page["messages"]] + seen
            if not page["has_more"]:
                break
            before = page["next_before"]
        self.assertEqual(seen, [str(m.message_id) for m in made])

    def test_identical_timestamps_are_ordered_deterministically(self):
        made = self.make_messages(7, same_time=True)  # same created_at -> ordered by id
        page = self.history(self.staff, limit=3).json()
        self.assertEqual([m["message_id"] for m in page["messages"]], [str(m.message_id) for m in made[4:]])
        page2 = self.history(self.staff, limit=3, before=page["next_before"]).json()
        self.assertEqual([m["message_id"] for m in page2["messages"]], [str(m.message_id) for m in made[1:4]])

    def test_limit_validation(self):
        self.make_messages(3)
        for bad in ("0", "101", "-1", "abc", "1.5", "", " 5", "1e2"):
            response = self.history(self.staff, limit=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("limit must be", response.json()["error"])
        self.assertEqual(self.history(self.staff, limit="100").json()["limit"], 100)
        self.assertEqual(self.history(self.staff, limit="1").json()["count"], 1)

    def test_cursor_and_parameter_validation(self):
        self.make_messages(2)
        for bad in ("not-a-uuid", "1", "' OR 1=1 --", str(_uuid_module.uuid4())):
            self.assertEqual(self.history(self.staff, before=bad).status_code, 400, bad)
        self.assertEqual(self.history(self.staff, page=2).status_code, 400)          # unknown parameter
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.url + "?limit=5&limit=6").status_code, 400)  # repeated parameter

    def test_response_exposes_no_private_data_and_is_not_cached(self):
        self.make_messages(1)
        response = self.history(self.staff)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("no-store", response["Cache-Control"])
        body = response.content.decode()
        for private in ("staff@private.example", "email", "password", "sender_id", '"id"', settings.SESSION_COOKIE_NAME):
            self.assertNotIn(private, body)
        self.assertEqual(set(response.json()["messages"][0]), {"type", "message_id", "sender", "message", "timestamp"})


class ChatMessageModelAndAdminTests(TestCase):

    def setUp(self):
        self.admin_user = get_user_model().objects.create_superuser("chat_admin", password=None)
        self.client.force_login(self.admin_user)
        self.message = ChatMessage.objects.create(sender=self.admin_user, sender_username="chat_admin", content="Admin can read this")

    def test_database_generates_timestamp_and_unique_id(self):
        self.assertIsNotNone(self.message.created_at)  # returned by INSERT ... RETURNING
        self.assertLess(abs((timezone.now() - self.message.created_at).total_seconds()), 60)
        other = ChatMessage.objects.create(sender=None, sender_username="someone", content="x")
        self.assertNotEqual(other.message_id, self.message.message_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ChatMessage.objects.create(message_id=self.message.message_id, sender_username="dup", content="dup")

    def test_database_constraints(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ChatMessage.objects.create(sender_username="x", content="")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ChatMessage.objects.create(sender_username="", content="x")
        with self.assertRaises(DataError), transaction.atomic():
            ChatMessage.objects.create(sender_username="x", content="y" * 1001)
        self.assertEqual(ChatMessage.MAX_LENGTH, MAX_CHAT_LENGTH)

    def test_admin_lists_and_searches_but_is_read_only(self):
        changelist = reverse("admin:account_chatmessage_changelist")
        self.assertContains(self.client.get(changelist), "Admin can read this")
        self.assertContains(self.client.get(changelist, {"q": "read this"}), "Admin can read this")
        self.assertNotContains(self.client.get(changelist, {"q": "nothing-matches"}), "Admin can read this")
        self.assertEqual(self.client.get(changelist, {"created_at__gte": "2000-01-01"}).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:account_chatmessage_add")).status_code, 403)
        change = reverse("admin:account_chatmessage_change", args=[self.message.pk])
        self.assertEqual(self.client.get(change).status_code, 200)  # view-only page
        self.client.post(change, {"content": "edited"})
        self.message.refresh_from_db()
        self.assertEqual(self.message.content, "Admin can read this")
        self.assertEqual(self.client.post(reverse("admin:account_chatmessage_delete", args=[self.message.pk]), {"post": "yes"}).status_code, 403)
        self.assertTrue(ChatMessage.objects.filter(pk=self.message.pk).exists())



# ---------------------------------------------------------------------------
# Single Room Chat practical, Step 3: Staff Chat page and client
# ---------------------------------------------------------------------------
import re
import shutil
import tempfile
from html import unescape
from pathlib import Path

ACCOUNT_DIR = Path(__file__).resolve().parent
CHAT_JS = ACCOUNT_DIR / "static" / "bank" / "js" / "chat.js"
CHAT_HARNESS = ACCOUNT_DIR / "js_tests" / "chat_harness.html"


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class ChatPageTests(TestCase):

    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user("chatpage_staff", password=None, is_staff=True)
        self.customer = User.objects.create_user("chatpage_customer", password=None, is_staff=False)
        self.inactive = User.objects.create_user("chatpage_inactive", password=None, is_staff=True, is_active=False)
        self.url = reverse("bank:chat")

    def test_url_is_chat(self):
        self.assertEqual(self.url, "/chat/")

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(self.url)
        self.assertRedirects(response, f"{reverse('bank:login')}?next=/chat/", fetch_redirect_response=False)

    def test_non_staff_and_inactive_users_are_refused(self):
        self.client.force_login(self.customer)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, "data-chat-root", status_code=403)
        self.client.logout()
        self.client.force_login(self.inactive)
        response = self.client.get(self.url)
        self.assertNotEqual(response.status_code, 200)
        self.assertNotIn(b"data-chat-root", response.content)

    def test_staff_page_has_chat_ui_and_data_sources(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])  # never_cache: no stale chat page after logout
        html = response.content.decode()
        self.assertIn("<title>Staff Chat · Banking Concurrency Lab</title>", html)
        self.assertIn('data-chat-ws-path="/ws/chat/"', html)
        self.assertIn(f'data-chat-history-url="{reverse("bank:chat_history")}"', html)
        self.assertIn('data-chat-username="chatpage_staff"', html)
        self.assertIn("General Room", html)
        for hook in ("data-chat-status", "data-chat-scroll", "data-chat-older", "data-chat-jump", "data-chat-form",
                     "data-chat-input", "data-chat-send", "data-chat-counter"):
            self.assertIn(hook, html, hook)
        self.assertIn('<label class="sr-only" for="chat-input">', html)  # accessible composer label
        self.assertIn('role="log"', html)
        self.assertIn("bank/js/chat.js", html)
        # The page renders no messages server-side: everything comes from the confirmed APIs.
        self.assertNotIn('class="chat-msg', html)

    def test_username_attribute_is_escaped(self):
        odd = get_user_model().objects.create_user('chat"<b>x', password=None, is_staff=True)
        self.client.force_login(odd)
        html = self.client.get(self.url).content.decode()
        self.assertIn('data-chat-username="chat&quot;&lt;b&gt;x"', html)
        self.assertNotIn('chat"<b>x', html)

    def test_sidebar_item_on_every_page_and_active_only_on_chat(self):
        self.client.force_login(self.staff)
        link = re.compile(r'<a title="Staff Chat" class="nav-link( is-active)?" href="/chat/"( aria-current="page")?>')
        for name in DASHBOARD_PAGES:
            html = self.client.get(reverse(name)).content.decode()
            match = link.search(html)
            self.assertIsNotNone(match, name)
            active = name == "bank:chat"
            self.assertEqual(bool(match.group(1)), active, name)
            self.assertEqual(bool(match.group(2)), active, name)
            self.assertIn('<use href="#i-chat">', html)
        chat_html = self.client.get(self.url).content.decode()
        self.assertEqual(chat_html.count('aria-current="page"'), 1)  # nothing else is marked active

    def test_staff_chat_is_reachable_from_the_mobile_more_drawer(self):
        # The mobile "More" button opens the same #sidebar, which contains the Staff Chat link.
        self.client.force_login(self.staff)
        html = self.client.get(reverse("bank:overview")).content.decode()
        sidebar = html[html.index('<aside class="sidebar" id="sidebar"'):html.index("</aside>")]
        self.assertIn('href="/chat/"', sidebar)
        self.assertIn('data-nav-open aria-controls="sidebar"', html)

    def test_chat_icons_exist_in_sprite(self):
        self.client.force_login(self.staff)
        html = self.client.get(self.url).content.decode()
        for symbol in ("i-chat", "i-send", "i-arrow-down"):
            self.assertIn(f'<symbol id="{symbol}"', html)

    def test_banking_notification_socket_is_unchanged_on_the_chat_page(self):
        self.client.force_login(self.staff)
        html = self.client.get(self.url).content.decode()
        self.assertIn('data-ws-path="/ws/notifications/"', html)  # banking client still connects as before
        self.assertIn("bank/js/app.js", html)
        app_js = (ACCOUNT_DIR / "static" / "bank" / "js" / "app.js").read_text()
        self.assertNotIn("/ws/chat/", app_js)
        self.assertNotIn("/ws/notifications/", CHAT_JS.read_text())

    def test_other_pages_do_not_load_the_chat_client(self):
        self.client.force_login(self.staff)
        for name in DASHBOARD_PAGES:
            if name == "bank:chat":
                continue
            html = self.client.get(reverse(name)).content.decode()
            self.assertNotIn("bank/js/chat.js", html, name)
            self.assertNotIn("data-chat-root", html, name)


class ChatClientSourceTests(TestCase):
    """Static safety checks on the chat client source."""

    def test_no_html_injection_sinks(self):
        source = CHAT_JS.read_text()
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            self.assertNotIn(sink, source, sink)

    def test_client_never_reads_cookies_or_storage(self):
        source = CHAT_JS.read_text()
        for api in ("document.cookie", "localStorage", "sessionStorage"):
            self.assertNotIn(api, source, api)

    def test_limits_match_the_server(self):
        source = CHAT_JS.read_text()
        self.assertIn(f"const MAX_LENGTH = {MAX_CHAT_LENGTH};", source)
        self.assertIn("const CLOSE_NOT_ALLOWED = 4003;", source)
        self.assertEqual(CLOSE_NOT_ALLOWED, 4003)
        self.assertIn("const PAGE_SIZE = 50;", source)
        self.assertIn('JSON.stringify({ type: "chat.message", message: draft.text })', source)


def find_chrome():
    candidates = [os.environ.get("CHROME_BIN"), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser")]
    return next((c for c in candidates if c and os.path.exists(c)), None)


def run_browser_harness(path, budget_ms=60000):
    """Open a harness page in headless Chrome and return its JSON results (or None and the output tail).
    budget_ms is VIRTUAL time: timers run instantly, so long backoffs and toast timeouts cost no real time."""
    with tempfile.TemporaryDirectory(prefix="js-harness-") as profile:
        completed = subprocess.run(
            [find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
             "--disable-extensions", "--allow-file-access-from-files", f"--user-data-dir={profile}",
             f"--virtual-time-budget={budget_ms}", "--window-size=1200,900", "--dump-dom", path.as_uri()],
            capture_output=True, text=True, timeout=180,
        )
    match = re.search(r"RESULTS:(.*?)</pre>", completed.stdout, re.S)
    return (json.loads(unescape(match.group(1))) if match else None), completed.stdout[-2000:]


@skipUnless(find_chrome(), "Google Chrome is not installed; browser harness skipped")
class ChatClientHarnessTests(TestCase):
    """Runs account/js_tests/chat_harness.html in headless Chrome (fake WebSocket, fake history API).

    Covers rendering order, date separators, safe rendering, dedupe, buffering during history load,
    load-older scroll preservation, the new-messages indicator, reconnection and reconciliation,
    4003 handling, bounded retries, composer limits, Enter/Shift+Enter, no repeated submissions,
    error and uncertain-message handling, and saved-but-broadcast-failed recovery.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with tempfile.TemporaryDirectory(prefix="chat-harness-") as profile:
            completed = subprocess.run(
                [find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                 "--disable-extensions", "--allow-file-access-from-files", f"--user-data-dir={profile}",
                 "--virtual-time-budget=30000", "--window-size=1200,900", "--dump-dom", CHAT_HARNESS.as_uri()],
                capture_output=True, text=True, timeout=180,
            )
        match = re.search(r"RESULTS:(.*?)</pre>", completed.stdout, re.S)
        cls.harness_results = json.loads(unescape(match.group(1))) if match else None
        cls.harness_output_tail = completed.stdout[-2000:]

    def test_harness_ran(self):
        self.assertIsNotNone(self.harness_results, self.harness_output_tail)
        self.assertGreaterEqual(len(self.harness_results), 40)

    def test_every_client_case_passes(self):
        self.assertIsNotNone(self.harness_results, self.harness_output_tail)
        for result in self.harness_results:
            with self.subTest(result["name"]):
                self.assertTrue(result["ok"], result.get("error"))


# ---------------------------------------------------------------------------
# Single Room Chat practical, Step 4: presence and typing
# ---------------------------------------------------------------------------
from asgiref.sync import async_to_sync

from . import chat_presence
from .chat_consumers import TYPING_THROTTLE_SECONDS


class ChatPresenceTests(WebSocketIsolationMixin, TransactionTestCase):
    """Presence and typing over the real ASGI app. Each test has its own Redis prefix (deleted afterwards)."""

    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    def setUp(self):
        self.prefix = f"{TEST_CHANNEL_PREFIX}:presence-{_uuid_module.uuid4().hex[:8]}"
        self._layers = override_settings(CHANNEL_LAYERS=isolated_channel_layers(self.prefix))
        self._layers.enable()
        User = get_user_model()
        self.alice = User.objects.create_user("pres_alice", password=None, is_staff=True, first_name="Alice", last_name="Admin")
        self.bob = User.objects.create_user("pres_bob", password=None, is_staff=True)
        self.carol = User.objects.create_user("pres_carol", password=None, is_staff=True)
        User.objects.create_user("pres_customer", password=None, is_staff=False)
        User.objects.create_user("pres_inactive", password=None, is_staff=True, is_active=False)

    def tearDown(self):
        try:
            delete_keys_with_prefix(self.prefix)
        finally:
            self._layers.disable()

    def session_key_for(self, user):
        client = self.client_class()
        client.force_login(user)
        return client.cookies[settings.SESSION_COOKIE_NAME].value

    async def join(self, user, subscribe=True):
        session_key = await database_sync_to_async(self.session_key_for)(user)
        headers = self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode())]
        communicator = self.track(WebsocketCommunicator(asgi_application, "/ws/chat/", headers=headers))
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        self.assertEqual((await communicator.receive_json_from())["type"], "connection.established")
        state = None
        if subscribe:
            await communicator.send_json_to({"type": "presence.subscribe"})
            state = await communicator.receive_json_from(timeout=3)
            self.assertEqual(state["type"], "presence.state")
        return communicator, session_key, state

    @staticmethod
    def online(state):
        return sorted(m["username"] for m in state["members"] if m["online"])

    async def next_presence(self, communicator):
        event = await communicator.receive_json_from(timeout=3)
        self.assertEqual(event["type"], "presence.state")
        return event

    # --- presence ---------------------------------------------------------

    async def test_subscribe_returns_all_active_staff_with_online_status_and_no_private_data(self):
        a, _, state = await self.join(self.alice)
        self.assertEqual([m["username"] for m in state["members"]], ["pres_alice", "pres_bob", "pres_carol"])
        self.assertEqual(self.online(state), ["pres_alice"])
        self.assertEqual(state["online_count"], 1)
        self.assertEqual(state["members"][0], {"username": "pres_alice", "name": "Alice Admin", "online": True})
        self.assertEqual(set(state), {"type", "version", "online_count", "members"})
        await a.disconnect()

    async def test_joining_and_leaving_broadcast_fresh_snapshots_with_increasing_versions(self):
        a, _, first = await self.join(self.alice)
        b, _, _ = await self.join(self.bob)
        joined = await self.next_presence(a)
        self.assertEqual((self.online(joined), joined["online_count"]), (["pres_alice", "pres_bob"], 2))
        self.assertGreater(joined["version"], first["version"])
        await b.disconnect()
        left = await self.next_presence(a)
        self.assertEqual(self.online(left), ["pres_alice"])
        self.assertGreater(left["version"], joined["version"])
        await a.disconnect()

    async def test_multiple_tabs_count_once_and_user_stays_online_until_the_last_tab_closes(self):
        a, _, _ = await self.join(self.alice)
        tab1, _, _ = await self.join(self.bob)
        self.assertEqual(self.online(await self.next_presence(a)), ["pres_alice", "pres_bob"])
        tab2, _, state = await self.join(self.bob)
        self.assertEqual(state["online_count"], 2)                 # bob counted once with two tabs
        self.assertTrue(await a.receive_nothing(timeout=0.4))      # no change, no broadcast
        await tab1.disconnect()
        self.assertTrue(await a.receive_nothing(timeout=0.4))      # bob still online in tab 2
        await tab2.disconnect()
        self.assertEqual(self.online(await self.next_presence(a)), ["pres_alice"])
        await a.disconnect()

    async def test_unsubscribed_clients_see_the_step3_protocol_only(self):
        quiet, _, _ = await self.join(self.carol, subscribe=False)  # e.g. the Postman practical
        b, _, _ = await self.join(self.bob)
        await b.send_json_to({"type": "typing.start"})
        await b.disconnect()
        self.assertTrue(await quiet.receive_nothing(timeout=0.5))
        await quiet.disconnect()

    async def test_expired_entries_are_swept_automatically_by_the_heartbeat(self):
        with mock.patch.object(chat_presence, "HEARTBEAT_SECONDS", 0.2), mock.patch.object(chat_presence, "PRESENCE_TTL_SECONDS", 2):
            a, _, _ = await self.join(self.alice)
            # A crashed server process left a connection behind for carol (no disconnect ever runs for it).
            await chat_presence.get_store().change(add=chat_presence.member_key(self.carol.pk, "crashed.process!x"), ttl=1.5)
            b, _, _ = await self.join(self.bob)                    # a normal change: carol (still unexpired) is online
            self.assertEqual(self.online(await self.next_presence(a)), ["pres_alice", "pres_bob", "pres_carol"])
            swept = await a.receive_json_from(timeout=5)            # after ~1.5 s a heartbeat sweeps it
            self.assertEqual(swept["type"], "presence.state")
            self.assertEqual(self.online(swept), ["pres_alice", "pres_bob"])
            await b.disconnect(); await a.disconnect()

    async def test_heartbeat_closes_a_revoked_session_and_it_goes_offline(self):
        with mock.patch.object(chat_presence, "HEARTBEAT_SECONDS", 0.2):
            a, _, _ = await self.join(self.alice)
            b, b_session, _ = await self.join(self.bob)
            await self.next_presence(a)
            await database_sync_to_async(lambda: Session.objects.filter(session_key=b_session).delete())()
            self.assertEqual(await b.receive_output(timeout=3), {"type": "websocket.close", "code": CLOSE_NOT_ALLOWED})
            self.assertEqual(self.online(await self.next_presence(a)), ["pres_alice"])
            await a.disconnect()

    async def test_presence_failure_does_not_break_chat(self):
        with mock.patch.object(chat_presence, "get_store", side_effect=ConnectionError("redis down")):
            a, _, _ = await self.join(self.alice, subscribe=False)
            await a.send_json_to({"type": "presence.subscribe"})
            self.assertEqual((await a.receive_json_from(timeout=3))["type"], "presence.unavailable")
            await a.send_json_to({"type": "chat.message", "message": "still works"})
            self.assertEqual((await a.receive_json_from(timeout=3))["message"], "still works")
            await a.disconnect()

    async def test_presence_keys_live_under_the_channel_layer_prefix(self):
        a, _, _ = await self.join(self.alice)

        def keys():
            import redis
            client = redis.Redis.from_url(settings.REDIS_URL)
            try:
                return sorted(k.decode() for k in client.scan_iter(match=f"{self.prefix}:presence:*"))
            finally:
                client.close()
        self.assertEqual(await database_sync_to_async(keys)(),
                         [f"{self.prefix}:presence:connections", f"{self.prefix}:presence:version"])
        await a.disconnect()

    # --- typing -----------------------------------------------------------

    async def test_typing_is_relayed_to_others_with_the_server_side_username(self):
        a, _, _ = await self.join(self.alice)
        b, _, _ = await self.join(self.bob)
        await self.next_presence(a)
        await b.send_json_to({"type": "typing.start"})
        self.assertEqual(await a.receive_json_from(timeout=3), {"type": "typing", "username": "pres_bob", "typing": True})
        self.assertTrue(await b.receive_nothing(timeout=0.3))       # not echoed to the typist
        await b.send_json_to({"type": "typing.start"})              # within the throttle window
        self.assertTrue(await a.receive_nothing(timeout=0.3))
        await b.send_json_to({"type": "typing.stop"})
        self.assertEqual(await a.receive_json_from(timeout=3), {"type": "typing", "username": "pres_bob", "typing": False})
        await b.send_json_to({"type": "typing.stop"})               # already stopped: nothing
        self.assertTrue(await a.receive_nothing(timeout=0.3))
        self.assertGreater(TYPING_THROTTLE_SECONDS, 1)
        await a.disconnect(); await b.disconnect()

    async def test_typing_cannot_impersonate_and_extra_fields_are_rejected(self):
        a, _, _ = await self.join(self.alice)
        b, _, _ = await self.join(self.bob)
        await self.next_presence(a)
        for frame in ({"type": "typing.start", "username": "pres_alice"}, {"type": "typing.stop", "typing": False},
                      {"type": "presence.subscribe", "room": "other"}):
            await b.send_json_to(frame)
            reply = await b.receive_json_from(timeout=3)
            self.assertEqual(reply["type"], "error")
            self.assertIn("Unexpected field", reply["message"])
        self.assertTrue(await a.receive_nothing(timeout=0.4))
        for forged in ("typing", "presence.state", "chat.typing", "chat.presence"):
            await b.send_json_to({"type": forged, "username": "pres_alice", "typing": True})
            self.assertIn("Unsupported message type", (await b.receive_json_from(timeout=3))["message"])
        self.assertTrue(await a.receive_nothing(timeout=0.4))
        await a.disconnect(); await b.disconnect()

    async def test_disconnect_while_typing_sends_stop_and_sending_ends_typing(self):
        a, _, _ = await self.join(self.alice)
        b, _, _ = await self.join(self.bob)
        await self.next_presence(a)
        await b.send_json_to({"type": "typing.start"})
        await a.receive_json_from(timeout=3)
        await b.send_json_to({"type": "chat.message", "message": "sent"})
        self.assertEqual((await a.receive_json_from(timeout=3))["message"], "sent")
        await b.send_json_to({"type": "typing.stop"})               # typing already ended by the message
        self.assertTrue(await a.receive_nothing(timeout=0.3))
        await b.send_json_to({"type": "typing.start"})
        self.assertTrue((await a.receive_json_from(timeout=3))["typing"])
        await b.disconnect()
        self.assertEqual(await a.receive_json_from(timeout=3), {"type": "typing", "username": "pres_bob", "typing": False})
        self.assertEqual(self.online(await self.next_presence(a)), ["pres_alice"])
        await a.disconnect()


class MemoryPresenceStoreTests(TestCase):
    """The in-process store used with the in-memory channel layer behaves like the Redis one."""

    def test_tabs_and_expiry(self):
        store = chat_presence.MemoryPresenceStore()
        change = async_to_sync(store.change)
        self.assertEqual(change(add="1:tab-a")[1], {1})
        before, after, v1 = change(add="1:tab-b")
        self.assertEqual((before, after), ({1}, {1}))
        self.assertEqual(change(remove="1:tab-a")[1], {1})
        self.assertEqual(change(add="2:crashed", ttl=-1)[1], {1, 2})   # expired already, swept next time
        before, after, v2 = change()
        self.assertEqual((before, after), ({1, 2}, {1}))
        self.assertGreater(v2, v1)
        self.assertEqual(change(remove="1:tab-b")[1], set())

    def test_state_lists_only_active_staff(self):
        User = get_user_model()
        staff = User.objects.create_user("mem_staff", password=None, is_staff=True)
        User.objects.create_user("mem_customer", password=None)
        state = chat_presence.presence_state({staff.pk, 999999}, 5)
        self.assertEqual(state, {"type": "presence.state", "version": 5, "online_count": 1,
                                 "members": [{"username": "mem_staff", "name": "", "online": True}]})


class ChatPresencePageTests(TestCase):

    def test_chat_page_has_members_panel_toggle_and_typing_line(self):
        staff = get_user_model().objects.create_user("presence_page_staff", password=None, is_staff=True)
        self.client.force_login(staff)
        html = self.client.get(reverse("bank:chat")).content.decode()
        self.assertIn('id="chat-members" data-chat-members', html)
        self.assertIn('aria-controls="chat-members" aria-expanded="false"', html)
        self.assertIn('data-chat-typing aria-live="polite" hidden', html)
        self.assertIn('data-chat-online-count>—<', html)        # no fake count before the server reports
        self.assertNotIn('<li class="chat-member', html)         # members come only from the live socket
        self.assertEqual(html.count("data-chat-root"), 1)


# ---------------------------------------------------------------------------
# Notification sounds (chat + banking)
# ---------------------------------------------------------------------------
SOUNDS_JS = ACCOUNT_DIR / "static" / "bank" / "js" / "sounds.js"


@skipUnless(find_chrome(), "Google Chrome is not installed; browser harness skipped")
class SoundHarnessTests(TestCase):
    """sounds.js (tones, prefs, autoplay, mute, volume, cross-tab dedupe, controls) and the app.js hooks."""

    def run_and_check(self, name, minimum):
        results, tail = run_browser_harness(ACCOUNT_DIR / "js_tests" / name)
        self.assertIsNotNone(results, tail)
        self.assertGreaterEqual(len(results), minimum)
        for result in results:
            with self.subTest(result["name"]):
                self.assertTrue(result["ok"], result.get("error"))

    def test_sound_engine(self):
        self.run_and_check("sounds_harness.html", 15)

    def test_dashboard_sound_hooks(self):
        self.run_and_check("app_sounds_harness.html", 8)

    def test_money_forms_stay_open_for_their_sound(self):
        """Step 14E.1: the tab that makes an operation can play its sound; every fallback is the normal submit."""
        self.run_and_check("submit_sound_harness.html", 11)


@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class ChatNotifyModeTests(WebSocketIsolationMixin, ChatSocketHelpers, TransactionTestCase):
    """/ws/chat/?mode=notify: receive-only, not counted as online."""

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user("notify_alice", password=None, is_staff=True)
        self.bob = User.objects.create_user("notify_bob", password=None, is_staff=True)
        self.customer = User.objects.create_user("notify_customer", password=None)

    async def open_notify(self, user):
        session_key = await database_sync_to_async(self.session_key_for)(user)
        headers = self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode())]
        communicator = self.track(WebsocketCommunicator(asgi_application, "/ws/chat/?mode=notify", headers=headers))
        connected, code = await communicator.connect()
        return communicator, connected, code, session_key

    async def test_notify_socket_receives_live_messages_and_says_its_mode(self):
        n, connected, _, _ = await self.open_notify(self.alice)
        self.assertTrue(connected)
        self.assertEqual(await n.receive_json_from(), {
            "type": "connection.established", "room": "single_room_chat", "username": "notify_alice",
            "message": "Connected to the single room chat", "mode": "notify"})
        b, _ = await self.join(self.bob)
        await self.say(b, "hello from bob")
        self.assertEqual((await n.receive_json_from(timeout=3))["message"], "hello from bob")
        await n.disconnect(); await b.disconnect()

    async def test_notify_socket_cannot_send_and_gets_no_presence_or_typing(self):
        n, _, _, _ = await self.open_notify(self.alice)
        await n.receive_json_from()
        b, _ = await self.join(self.bob)
        await b.send_json_to({"type": "presence.subscribe"})
        state = await b.receive_json_from(timeout=3)
        self.assertEqual(sorted(m["username"] for m in state["members"] if m["online"]), ["notify_bob"])  # alice not online
        for frame in ({"type": "chat.message", "message": "x"}, {"type": "typing.start"}, {"type": "presence.subscribe"}):
            await n.send_json_to(frame)
            self.assertIn("only receives notifications", (await n.receive_json_from(timeout=3))["message"])
        await n.send_json_to({"type": "ping"})
        self.assertEqual(await n.receive_json_from(timeout=3), {"type": "pong"})
        await b.send_json_to({"type": "typing.start"})
        self.assertTrue(await n.receive_nothing(timeout=0.4))
        self.assertTrue(await b.receive_nothing(timeout=0.3))   # nothing was sent by the notify socket
        self.assertEqual(await database_sync_to_async(chat_count)(), 0)
        await n.disconnect(); await b.disconnect()

    async def test_notify_socket_follows_the_same_access_rules(self):
        _, connected, _, _ = await self.open_notify(self.customer)
        self.assertFalse(connected)
        n, _, _, session_key = await self.open_notify(self.alice)
        await n.receive_json_from()
        await database_sync_to_async(lambda: Session.objects.filter(session_key=session_key).delete())()
        b, _ = await self.join(self.bob)
        await self.say(b, "not for a revoked session")
        self.assertEqual(await n.receive_output(timeout=3), {"type": "websocket.close", "code": CLOSE_NOT_ALLOWED})
        await b.disconnect()

    async def test_unknown_mode_is_a_normal_connection(self):
        session_key = await database_sync_to_async(self.session_key_for)(self.alice)
        headers = self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode())]
        communicator = self.track(WebsocketCommunicator(asgi_application, "/ws/chat/?mode=other", headers=headers))
        await communicator.connect()
        self.assertNotIn("mode", await communicator.receive_json_from())
        await communicator.disconnect()


@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class WebSocketIsolationTests(TransactionTestCase):
    """Step 14D.1 regression tests for WebSocketIsolationMixin. Each probe runs a wrapped
    async test body directly, in its own event loop, exactly as Django runs async tests."""

    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def probe(self, body):
        class Probe(WebSocketIsolationMixin, TransactionTestCase):  # local: never collected as a test
            async def test_probe(self):
                await body(self)
        async_to_sync(Probe.test_probe)(Probe("test_probe"))

    def test_sockets_are_disconnected_even_when_the_test_fails(self):
        user = get_user_model().objects.create_user("iso_staff", password=None, is_staff=True)
        client = self.client_class()
        client.force_login(user)
        headers = self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}".encode())]

        async def fails_with_an_open_socket(probe):
            socket = probe.track(WebsocketCommunicator(asgi_application, "/ws/chat/", headers=headers))
            self.assertTrue((await socket.connect())[0])
            self.assertEqual((await socket.receive_json_from())["type"], "connection.established")
            self.assertEqual(await database_sync_to_async(group_size)(CHAT_GROUP), 1)
            raise AssertionError("deliberate failure with an open socket")

        with self.assertRaises(AssertionError) as caught:
            self.probe(fails_with_an_open_socket)
        self.assertEqual(str(caught.exception), "deliberate failure with an open socket")  # original failure kept
        self.assertFalse(getattr(caught.exception, "__notes__", None))  # the clean disconnect had no problems
        self.assertEqual(channel_layers.backends, {})  # the probe's layer instance was discarded
        self.assertEqual(group_size(CHAT_GROUP), 0)  # the socket left the group although the test failed

    def test_a_crashed_consumer_fails_an_otherwise_passing_test(self):
        async def exploding_app(scope, receive, send):
            raise RuntimeError("consumer exploded")

        async def passes_but_its_consumer_crashed(probe):
            probe.track(WebsocketCommunicator(exploding_app, "/ws/chat/")).future  # start the application
            await asyncio.sleep(0.05)

        with self.assertRaises(AssertionError) as caught:
            self.probe(passes_but_its_consumer_crashed)
        self.assertIn("/ws/chat/: consumer crashed: RuntimeError('consumer exploded')", str(caught.exception))

    def test_loop_bound_layer_state_never_reaches_the_next_test(self):
        layers = []

        async def cancels_a_receive_during_clean_up(probe):
            # What a consumer disconnect does: a receive() is cancelled right after a
            # message arrived, while channels_redis's clean-up task holds its channel lock.
            layer = get_channel_layer()
            layers.append(layer)
            channel = await layer.new_channel()
            await layer.send(channel, {"type": "probe.message"})
            await layer.receive(channel)
            waiter = asyncio.ensure_future(layer.receive(channel))
            for _ in range(5):
                await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

        async def receives_back_to_back(probe):
            # Every receive after the first has to wait for the previous clean-up lock.
            layer = get_channel_layer()
            layers.append(layer)
            channel = await layer.new_channel()
            for number in range(3):
                await layer.send(channel, {"type": "probe.message", "number": number})
            received = [(await asyncio.wait_for(layer.receive(channel), 5))["number"] for _ in range(3)]
            probe.assertEqual(received, [0, 1, 2])

        self.probe(cancels_a_receive_during_clean_up)
        self.probe(receives_back_to_back)
        self.assertIsNot(layers[0], layers[1])


class SoundControlPageTests(TestCase):

    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("sound_staff", password=None, is_staff=True))

    def test_every_dashboard_page_has_the_sound_control_and_loads_sounds_before_app(self):
        for name in DASHBOARD_PAGES:
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn("data-sound-root", html, name)
            self.assertIn('aria-controls="sound-panel"', html, name)
            for hook in ("data-sound-enabled", "data-sound-volume", "data-sound-chat", "data-sound-banking",
                         'data-sound-test="chat"', 'data-sound-test="deposit"', "data-sound-status"):
                self.assertIn(hook, html, f"{name}: {hook}")
            self.assertLess(html.index("bank/js/sounds.js"), html.index("bank/js/app.js"), name)
            self.assertIn('<symbol id="i-volume-off"', html)

    def test_chat_notify_socket_on_every_page_except_chat(self):
        for name in DASHBOARD_PAGES:
            html = self.client.get(reverse(name)).content.decode()
            expected = name != "bank:chat"
            self.assertEqual('data-chat-notify-path="/ws/chat/?mode=notify"' in html, expected, name)
            self.assertIn('data-ws-path="/ws/notifications/"', html, name)   # banking socket unchanged

    def test_login_page_has_no_sounds(self):
        self.client.logout()
        html = self.client.get(reverse("bank:login")).content.decode()
        self.assertNotIn("sounds.js", html)
        self.assertNotIn("data-sound-root", html)

    def test_sound_sources_are_safe_and_use_no_files(self):
        for path in (SOUNDS_JS, ACCOUNT_DIR / "static" / "bank" / "js" / "app.js", CHAT_JS):
            source = path.read_text()
            sinks = re.findall(r"\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\(|document\.write\(|\beval\(|document\.cookie", source)
            self.assertEqual(sinks, [], path.name)
        sounds = SOUNDS_JS.read_text()
        for remote in ("http://", "https://", ".mp3", ".wav", ".ogg", "new Audio("):
            self.assertNotIn(remote, sounds, remote)     # tones are synthesised, nothing fetched
        self.assertIn("navigator.locks", sounds)
        self.assertIn('"bankLab.sound.prefs"', sounds)


# ---------------------------------------------------------------------------
# Step 14C: Accounts dashboard, deposit, withdrawal and transfer forms
#
# Every test creates its own temporary accounts in the isolated TEST database.
# The real ACC001 / ACC002 accounts are never touched.
# ---------------------------------------------------------------------------

import time
from urllib.parse import parse_qs, urlparse

from django.core import signing

from . import operations

# These tests never deliver real WebSocket events: send_event is stubbed (CaptureEvents still records
# what WOULD be sent). Real delivery from worker threads would leave channel-layer state behind for
# the WebSocket tests that run later.
NO_LIVE_DELIVERY = mock.patch.object(notifications, "send_event", new=lambda event: True)

TOKEN_RE = re.compile(r'name="token" value="([^"]+)"')


def form_token(response):
    match = TOKEN_RE.search(response.content.decode())
    assert match, "no form token in the page"
    return unescape(match.group(1))


def balances(*accounts):
    return [Account.objects.get(pk=a.pk).balance for a in accounts]


class BankingPageMixin:
    def make_staff(self, username="ops_staff"):
        return get_user_model().objects.create_user(username, password=None, is_staff=True)

    def make_accounts(self):
        self.a = Account.objects.create(account_number="T14-A", name="Alice Tester", balance=Decimal("1000.00"))
        self.b = Account.objects.create(account_number="T14-B", name="Bob Tester", balance=Decimal("500.00"))

    def open_form(self, name, client=None, **params):
        response = (client or self.client).get(reverse(name), params)
        self.assertEqual(response.status_code, 200)
        return form_token(response)

    def post(self, name, data, client=None):
        return (client or self.client).post(reverse(name), data)

    def assert_receipt_redirect(self, response, name, replayed=False):
        self.assertEqual(response.status_code, 302, response.content.decode()[:500])
        location = urlparse(response["Location"])
        self.assertEqual(location.path, reverse(name))
        query = parse_qs(location.query)
        self.assertIn("receipt", query)
        self.assertEqual(query.get("replayed") == ["1"], replayed)
        return response["Location"]


@NO_LIVE_DELIVERY
class AccountsPageTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.client.force_login(self.make_staff())

    def test_empty_database_shows_empty_state_and_zero_totals(self):
        response = self.client.get(reverse("bank:accounts"))
        self.assertContains(response, "No accounts yet")
        self.assertContains(response, '<p class="stat-value" data-accounts-total>0</p>', html=False)
        self.assertContains(response, '<p class="stat-value" data-accounts-balance>0.00</p>', html=False)

    def test_lists_every_account_with_totals_from_the_database(self):
        self.make_accounts()
        Account.objects.create(account_number="T14-C", name="Carol Tester", balance=Decimal("1234567.89"))
        services.deposit(self.a.pk, Decimal("10.00"))
        response = self.client.get(reverse("bank:accounts"))
        html = response.content.decode()
        self.assertIn("data-accounts-total>3<", html)
        self.assertIn("data-accounts-balance>1,236,077.89<", html)  # 1010 + 500 + 1234567.89
        for account in Account.objects.all():
            self.assertIn(account.account_number, html)
            self.assertIn(escape(account.name), html)
            self.assertIn(f'href="{reverse("bank:account_detail", args=[account.pk])}"', html)
            self.assertIn(f'href="{reverse("bank:deposit")}?account={account.pk}"', html)
            self.assertIn(f'href="{reverse("bank:withdrawal")}?account={account.pk}"', html)
            self.assertIn(f'href="{reverse("bank:transfer")}?from={account.pk}"', html)
        self.assertIn("1,010.00", html)
        self.assertIn(self.a.created_at.strftime("%-d %b %Y"), html)
        self.assertNotIn("Planned for Step 14C", html)

    def test_search_by_number_and_by_holder_name(self):
        self.make_accounts()
        html = self.client.get(reverse("bank:accounts"), {"q": "t14-b"}).content.decode()
        self.assertIn("Bob Tester", html)
        self.assertNotIn("Alice Tester", html)
        self.assertIn("1 of 2 accounts match", html)
        html = self.client.get(reverse("bank:accounts"), {"q": "alice"}).content.decode()
        self.assertIn("Alice Tester", html)
        self.assertNotIn("Bob Tester", html)
        # totals always describe ALL accounts
        self.assertIn("data-accounts-balance>1,500.00<", html)

    def test_search_without_match_and_hostile_input_is_escaped(self):
        self.make_accounts()
        response = self.client.get(reverse("bank:accounts"), {"q": '<script>alert(1)</script>' + "x" * 500})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No accounts match")
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")

    def test_detail_page_shows_account_and_only_its_recent_transactions(self):
        self.make_accounts()
        services.deposit(self.a.pk, Decimal("25.00"))
        services.transfer(self.a.pk, self.b.pk, Decimal("100.00"))
        services.deposit(self.b.pk, Decimal("7.00"))
        a_refs = [operations.transaction_reference(t) for t in self.a.transactions.all()]
        b_only = operations.transaction_reference(self.b.transactions.get(transaction_type=Transaction.DEPOSIT))
        response = self.client.get(reverse("bank:account_detail", args=[self.a.pk]))
        self.assertContains(response, "Alice Tester")
        self.assertContains(response, "T14-A")
        self.assertContains(response, "925.00")  # 1000 + 25 - 100
        for ref in a_refs:
            self.assertContains(response, ref)
        self.assertNotContains(response, b_only)
        self.assertContains(response, "Transfer out")
        self.assertContains(response, f'href="{reverse("bank:deposit")}?account={self.a.pk}"')

    def test_detail_recent_transactions_are_limited_and_empty_state(self):
        self.make_accounts()
        response = self.client.get(reverse("bank:account_detail", args=[self.b.pk]))
        self.assertContains(response, "No transactions on this account yet")
        for _ in range(12):
            services.deposit(self.b.pk, Decimal("1.00"))
        response = self.client.get(reverse("bank:account_detail", args=[self.b.pk]))
        self.assertEqual(len(response.context["recent"]), 10)
        self.assertContains(response, "Latest 10 of 12")

    def test_unknown_account_is_404(self):
        self.assertEqual(self.client.get(reverse("bank:account_detail", args=[987654])).status_code, 404)

    def test_accounts_pages_never_write_banking_data(self):
        self.make_accounts()
        for url in (reverse("bank:accounts"), reverse("bank:account_detail", args=[self.a.pk])):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).status_code, 200)
            writes = [q["sql"] for q in queries.captured_queries
                      if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                      and "django_session" not in q["sql"]]
            self.assertEqual(writes, [], url)
        self.assertEqual(balances(self.a, self.b), [Decimal("1000.00"), Decimal("500.00")])


BANKING_PAGES_14C = ["bank:accounts", "bank:deposit", "bank:withdrawal", "bank:transfer"]
MONEY_PAGES = ["bank:deposit", "bank:withdrawal", "bank:transfer"]


@NO_LIVE_DELIVERY
class BankingAccessTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        User = get_user_model()
        self.customer = User.objects.create_user("ops_customer", password=None, is_staff=False)
        self.inactive = User.objects.create_user("ops_inactive", password=None, is_staff=True, is_active=False)

    def money_posts(self):
        return {
            "bank:deposit": {"account": self.a.pk, "amount": "10.00", "token": "x"},
            "bank:withdrawal": {"account": self.a.pk, "amount": "10.00", "token": "x"},
            "bank:transfer": {"from_account": self.a.pk, "to_account": self.b.pk, "amount": "10.00", "token": "x"},
        }

    def assert_nothing_moved(self):
        self.assertEqual(balances(self.a, self.b), [Decimal("1000.00"), Decimal("500.00")])
        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_anonymous_is_redirected_and_cannot_post(self):
        detail = reverse("bank:account_detail", args=[self.a.pk])
        for url in [reverse(n) for n in BANKING_PAGES_14C] + [detail]:
            self.assertRedirects(self.client.get(url), f"{reverse('bank:login')}?next={url}",
                                 fetch_redirect_response=False)
        for name, data in self.money_posts().items():
            self.assertEqual(self.client.post(reverse(name), data).status_code, 302)
        self.assert_nothing_moved()

    def test_non_staff_gets_403_without_data_and_cannot_post(self):
        self.client.force_login(self.customer)
        detail = reverse("bank:account_detail", args=[self.a.pk])
        for url in [reverse(n) for n in BANKING_PAGES_14C] + [detail]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403, url)
            self.assertNotContains(response, "Alice Tester", status_code=403)
            self.assertNotContains(response, "1,000.00", status_code=403)
        for name, data in self.money_posts().items():
            self.assertEqual(self.client.post(reverse(name), data).status_code, 403)
        self.assert_nothing_moved()

    def test_inactive_staff_is_treated_as_logged_out(self):
        self.client.force_login(self.inactive)
        for name, data in self.money_posts().items():
            self.assertEqual(self.client.post(reverse(name), data).status_code, 302)
        self.assert_nothing_moved()

    def test_revoked_staff_cannot_use_an_already_open_form(self):
        staff = self.make_staff()
        self.client.force_login(staff)
        token = self.open_form("bank:deposit")
        get_user_model().objects.filter(pk=staff.pk).update(is_staff=False)
        response = self.post("bank:deposit", {"account": self.a.pk, "amount": "10.00", "token": token})
        self.assertEqual(response.status_code, 403)
        self.assert_nothing_moved()

    def test_money_pages_only_accept_get_and_post(self):
        self.client.force_login(self.make_staff())
        for name in MONEY_PAGES:
            self.assertEqual(self.client.put(reverse(name)).status_code, 405)
            self.assertEqual(self.client.delete(reverse(name)).status_code, 405)
        self.assert_nothing_moved()

    def test_csrf_is_enforced_on_every_money_form(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.make_staff())
        for name, data in self.money_posts().items():
            data["token"] = self.open_form(name, client=client)
            self.assertEqual(client.post(reverse(name), data).status_code, 403, name)
        self.assert_nothing_moved()

    def test_forms_render_csrf_token_and_labelled_fields(self):
        self.client.force_login(self.make_staff())
        for name in MONEY_PAGES:
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn("csrfmiddlewaretoken", html)
            self.assertIn('method="post"', html)
            for field in re.findall(r'<(?:select|input) [^>]*id="(id_[a-z_]+)"', html):
                if field != "id_token":
                    self.assertIn(f'<label for="{field}">', html, f"{name}: {field} has no label")
            self.assertNotIn('type="hidden" name="amount"', html)
            self.assertNotIn('name="balance"', html)  # balances are never submitted by the browser


@NO_LIVE_DELIVERY
class DepositPageTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        self.staff = self.make_staff()
        self.client.force_login(self.staff)

    def deposit(self, amount="250.50", account=None, token=None):
        token = token or self.open_form("bank:deposit")
        return self.post("bank:deposit", {"account": (account or self.a).pk, "amount": amount, "token": token}), token

    def test_page_shows_selector_holder_balance_summary_and_confirm(self):
        response = self.client.get(reverse("bank:deposit"), {"account": self.a.pk})
        html = response.content.decode()
        self.assertIn('<option value="%d" selected>T14-A · Alice Tester</option>' % self.a.pk, html)
        self.assertIn("T14-B · Bob Tester", html)
        self.assertIn("Current balance", html)
        self.assertIn("1,000.00", html)
        self.assertIn("Transaction summary", html)
        self.assertIn("Confirm Deposit", html)
        self.assertIn('id="op-accounts"', html)
        self.assertIn("/static/bank/js/banking.js", html)
        self.assertIn('inputmode="decimal"', html)

    def test_prefill_ignores_unknown_or_invalid_ids(self):
        for value in ("999999", "abc", "-1", "1.5"):
            response = self.client.get(reverse("bank:deposit"), {"account": value})
            self.assertEqual(response.status_code, 200)
            self.assertNotRegex(response.content.decode(), r'<option value="\d+" selected>')

    def test_successful_deposit_uses_post_redirect_get_and_shows_reference(self):
        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True):
            response, token = self.deposit("250.50")
        location = self.assert_receipt_redirect(response, "bank:deposit")
        self.assertEqual(balances(self.a), [Decimal("1250.50")])
        record = Transaction.objects.get()
        self.assertEqual((record.transaction_type, record.amount, record.balance_after),
                         (Transaction.DEPOSIT, Decimal("250.50"), Decimal("1250.50")))
        key = IdempotencyRecord.objects.get().key
        self.assertTrue(key.startswith(f"web:deposit:{self.staff.pk}:"), key)
        self.assertNotIn(key.split(":")[-1], location)  # only the signed token is in the URL, not the raw key

        reference = operations.transaction_reference(record)
        self.assertEqual(len(capture.events), 1)
        self.assertEqual(capture.events[0]["reference"], reference)
        self.assertEqual(capture.events[0]["type"], notifications.DEPOSIT_SUCCESS)

        receipt = self.client.get(location)
        self.assertContains(receipt, "Deposit successful")
        self.assertContains(receipt, '<option value="%d" selected>' % self.a.pk)  # next deposit: same account
        self.assertContains(receipt, reference)
        self.assertContains(receipt, "1,250.50")
        self.assertNotEqual(form_token(receipt), token)  # a fresh form for the next deposit

    def test_refreshing_the_receipt_never_repeats_the_deposit(self):
        response, _ = self.deposit("10.00")
        location = response["Location"]
        for _ in range(3):
            self.assertContains(self.client.get(location), "Deposit successful")
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(balances(self.a), [Decimal("1010.00")])

    def test_double_submit_with_same_form_moves_money_once_and_notifies_once(self):
        token = self.open_form("bank:deposit")
        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True):
            first, _ = self.deposit("75.00", token=token)
            second, _ = self.deposit("75.00", token=token)
            third, _ = self.deposit("75.00", token=token)
        self.assert_receipt_redirect(first, "bank:deposit")
        replay_location = self.assert_receipt_redirect(second, "bank:deposit", replayed=True)
        self.assert_receipt_redirect(third, "bank:deposit", replayed=True)
        self.assertEqual(balances(self.a), [Decimal("1075.00")])
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(IdempotencyRecord.objects.count(), 1)
        self.assertEqual(len(capture.events), 1)
        page = self.client.get(replay_location)
        self.assertContains(page, "was already completed")
        self.assertContains(page, operations.transaction_reference(Transaction.objects.get()))

    def test_same_form_with_different_amount_is_an_idempotency_conflict(self):
        token = self.open_form("bank:deposit")
        self.deposit("75.00", token=token)
        response, _ = self.deposit("80.00", token=token)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "already submitted with different details", status_code=409)
        self.assertNotEqual(form_token(response), token)  # the form is reset with a new token
        self.assertEqual(balances(self.a), [Decimal("1075.00")])
        self.assertEqual(Transaction.objects.count(), 1)

    def test_invalid_amounts_are_rejected_without_changes(self):
        for amount in ("", "   ", "abc", "0", "0.00", "-5", "-0.01", "1.234", "1e3", "NaN", "Infinity",
                       "10000000000.00", "1,000", "12.5.6", "9" * 25):
            response, _ = self.deposit(amount)
            self.assertEqual(response.status_code, 400, amount)
            self.assertContains(response, 'aria-invalid="true"', status_code=400)
            self.assertContains(response, "Nothing was changed", status_code=400)
        self.assertEqual(balances(self.a), [Decimal("1000.00")])
        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_valid_amount_formats(self):
        for amount, expected in (("1", "1001.00"), ("0.01", "1001.01"), (" 2.5 ", "1003.51")):
            response, _ = self.deposit(amount)
            self.assert_receipt_redirect(response, "bank:deposit")
            self.assertEqual(balances(self.a), [Decimal(expected)])

    def test_invalid_account_ids_are_rejected(self):
        for value in ("999999", "abc", "", "-1", "1 OR 1=1"):
            token = self.open_form("bank:deposit")
            response = self.post("bank:deposit", {"account": value, "amount": "5.00", "token": token})
            self.assertEqual(response.status_code, 400, value)
            self.assertContains(response, "Select", status_code=400)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_deposit_over_the_database_limit_is_rejected(self):
        Account.objects.filter(pk=self.a.pk).update(balance=services.MAX_AMOUNT - Decimal("1.00"))
        response, _ = self.deposit("5.00")
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "over the maximum", status_code=400)
        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_extra_post_fields_cannot_change_the_result(self):
        token = self.open_form("bank:deposit")
        response = self.post("bank:deposit", {"account": self.a.pk, "amount": "5.00", "token": token,
                                              "balance": "999999.00", "idempotency_key": "attacker-key",
                                              "to_account": self.b.pk})
        self.assert_receipt_redirect(response, "bank:deposit")
        self.assertEqual(balances(self.a, self.b), [Decimal("1005.00"), Decimal("500.00")])
        self.assertFalse(IdempotencyRecord.objects.filter(key="attacker-key").exists())


@NO_LIVE_DELIVERY
class FormTokenTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        self.staff = self.make_staff()
        self.client.force_login(self.staff)

    def post_deposit(self, token, client=None):
        return self.post("bank:deposit", {"account": self.a.pk, "amount": "5.00", "token": token}, client=client)

    def test_missing_token(self):
        response = self.post_deposit("")
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "missing its security token", status_code=403)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_forged_or_modified_token(self):
        token = self.open_form("bank:deposit")
        for bad in ("not-a-token", token[:-2] + ("AA" if not token.endswith("AA") else "BB"),
                    signing.dumps({"u": self.staff.pk, "o": "deposit", "s": "x", "n": "0" * 32}, salt="wrong-salt")):
            response = self.post_deposit(bad)
            self.assertEqual(response.status_code, 403)
            self.assertContains(response, "could not be verified", status_code=403)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_token_from_another_operation_user_or_session_is_rejected(self):
        withdrawal_token = self.open_form("bank:withdrawal")
        self.assertEqual(self.post_deposit(withdrawal_token).status_code, 403)

        other = Client()
        other.force_login(self.make_staff("ops_other"))
        self.assertEqual(self.post_deposit(self.open_form("bank:deposit", client=other)).status_code, 403)

        same_user_new_session = Client()
        same_user_new_session.force_login(self.staff)
        old_token = self.open_form("bank:deposit")
        response = self.post_deposit(old_token, client=same_user_new_session)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "different session", status_code=403)
        self.assertEqual(Transaction.objects.count(), 0)
        # the rejected form comes back with a fresh, usable token
        fresh = form_token(response)
        self.assert_receipt_redirect(self.post_deposit(fresh, client=same_user_new_session), "bank:deposit")

    def test_expired_token_is_rejected_and_replaced(self):
        token = self.open_form("bank:deposit")
        with mock.patch("django.core.signing.time.time", return_value=time.time() + operations.FORM_MAX_AGE + 60):
            response = self.post_deposit(token)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "expired", status_code=400)
        self.assertNotEqual(form_token(response), token)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_receipt_of_another_user_is_not_shown(self):
        token = self.open_form("bank:deposit")
        location = self.post_deposit(token)["Location"]
        other = Client()
        other.force_login(self.make_staff("ops_other"))
        response = other.get(location)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Deposit successful")
        self.assertContains(response, "no longer available")

    def test_idempotency_key_is_derived_on_the_server(self):
        token = self.open_form("bank:deposit")
        self.post_deposit(token)
        key = IdempotencyRecord.objects.get().key
        nonce = signing.loads(token, salt=operations.TOKEN_SALT)["n"]
        self.assertEqual(key, f"web:deposit:{self.staff.pk}:{nonce}")
        self.assertLessEqual(len(key), services.MAX_KEY_LENGTH)


@NO_LIVE_DELIVERY
class WithdrawalPageTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        self.client.force_login(self.make_staff())

    def withdraw(self, amount, account=None, token=None):
        token = token or self.open_form("bank:withdrawal")
        return self.post("bank:withdrawal", {"account": (account or self.a).pk, "amount": amount, "token": token})

    def test_page_shows_available_balance_and_confirm(self):
        html = self.client.get(reverse("bank:withdrawal"), {"account": self.a.pk}).content.decode()
        self.assertIn("Available balance", html)
        self.assertIn("1,000.00", html)
        self.assertIn("Confirm Withdrawal", html)

    def test_successful_withdrawal(self):
        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True):
            response = self.withdraw("400.25")
        location = self.assert_receipt_redirect(response, "bank:withdrawal")
        self.assertEqual(balances(self.a), [Decimal("599.75")])
        record = Transaction.objects.get()
        self.assertEqual(record.transaction_type, Transaction.WITHDRAWAL)
        self.assertEqual([e["type"] for e in capture.events], [notifications.WITHDRAWAL_SUCCESS])
        page = self.client.get(location)
        self.assertContains(page, "Withdrawal successful")
        self.assertContains(page, operations.transaction_reference(record))
        self.assertContains(page, "599.75")

    def test_withdrawing_the_exact_balance_is_allowed(self):
        self.assert_receipt_redirect(self.withdraw("1000.00"), "bank:withdrawal")
        self.assertEqual(balances(self.a), [Decimal("0.00")])

    def test_insufficient_funds_is_rejected_with_the_real_balance(self):
        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True):
            response = self.withdraw("1000.01")
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Insufficient funds", status_code=409)
        self.assertContains(response, "1,000.00", status_code=409)
        self.assertContains(response, "Nothing was withdrawn", status_code=409)
        self.assertEqual(balances(self.a), [Decimal("1000.00")])
        self.assertEqual((Transaction.objects.count(), IdempotencyRecord.objects.count()), (0, 0))
        self.assertEqual(capture.events, [])

    def test_backend_rejects_insufficient_funds_even_if_the_page_showed_an_old_balance(self):
        token = self.open_form("bank:withdrawal", account=self.a.pk)  # page shows 1,000.00
        services.withdraw(self.a.pk, Decimal("900.00"))                # someone else withdraws meanwhile
        response = self.withdraw("500.00", token=token)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "available balance of 100.00", status_code=409)
        self.assertEqual(balances(self.a), [Decimal("100.00")])
        # after the rejection the same form can be corrected and submitted
        self.assert_receipt_redirect(self.withdraw("100.00", token=token), "bank:withdrawal")
        self.assertEqual(balances(self.a), [Decimal("0.00")])

    def test_invalid_amount(self):
        for amount in ("-10", "0", "abc", "5.555"):
            self.assertEqual(self.withdraw(amount).status_code, 400, amount)
        self.assertEqual(balances(self.a), [Decimal("1000.00")])


@NO_LIVE_DELIVERY
class TransferPageTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        self.client.force_login(self.make_staff())

    def transfer(self, amount, sender=None, receiver=None, token=None):
        token = token or self.open_form("bank:transfer")
        return self.post("bank:transfer", {"from_account": (sender or self.a).pk,
                                           "to_account": (receiver or self.b).pk, "amount": amount, "token": token})

    def test_page_has_sender_receiver_summary_and_confirm(self):
        html = self.client.get(reverse("bank:transfer"), {"from": self.a.pk}).content.decode()
        self.assertIn("From account (sender)", html)
        self.assertIn("To account (receiver)", html)
        self.assertIn("Transfer summary", html)
        self.assertIn("Confirm Transfer", html)
        self.assertIn('<option value="%d" selected>T14-A · Alice Tester</option>' % self.a.pk, html)

    def test_transfer_needs_two_accounts(self):
        self.b.delete()
        response = self.client.get(reverse("bank:transfer"))
        self.assertContains(response, "A transfer needs two accounts")
        self.assertNotContains(response, "Confirm Transfer")

    def test_successful_transfer_one_notification_two_records(self):
        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True):
            response = self.transfer("300.00")
        location = self.assert_receipt_redirect(response, "bank:transfer")
        self.assertEqual(balances(self.a, self.b), [Decimal("700.00"), Decimal("800.00")])
        out_row = Transaction.objects.get(transaction_type=Transaction.TRANSFER_OUT)
        in_row = Transaction.objects.get(transaction_type=Transaction.TRANSFER_IN)
        self.assertEqual(len(capture.events), 1)
        self.assertEqual(capture.events[0]["reference"], operations.transaction_reference(out_row))
        self.assertEqual(capture.events[0]["related_reference"], operations.transaction_reference(in_row))
        page = self.client.get(location)
        self.assertContains(page, "Transfer successful")
        self.assertEqual((page.context["form"]["from_account"].value(), page.context["form"]["to_account"].value()),
                         (self.a.pk, self.b.pk))
        self.assertContains(page, operations.transaction_reference(out_row))
        self.assertContains(page, operations.transaction_reference(in_row))
        self.assertContains(page, "700.00")
        self.assertContains(page, "800.00")

    def test_same_account_transfer_is_rejected(self):
        response = self.transfer("10.00", sender=self.a, receiver=self.a)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "must be a different account", status_code=400)
        self.assertEqual((Transaction.objects.count(), IdempotencyRecord.objects.count()), (0, 0))

    def test_missing_or_unknown_accounts_are_rejected(self):
        token = self.open_form("bank:transfer")
        for data in ({"from_account": self.a.pk, "to_account": 999999}, {"from_account": 999999, "to_account": self.b.pk},
                     {"from_account": self.a.pk}, {"to_account": self.b.pk}, {"from_account": "x", "to_account": "y"}):
            response = self.post("bank:transfer", {**data, "amount": "10.00", "token": token})
            self.assertEqual(response.status_code, 400, data)
        self.assertEqual(balances(self.a, self.b), [Decimal("1000.00"), Decimal("500.00")])

    def test_insufficient_funds_and_invalid_amounts(self):
        response = self.transfer("1000.01")
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Nothing was transferred", status_code=409)
        for amount in ("0", "-1", "0.001", "abc"):
            self.assertEqual(self.transfer(amount).status_code, 400, amount)
        self.assertEqual(balances(self.a, self.b), [Decimal("1000.00"), Decimal("500.00")])
        self.assertEqual(Transaction.objects.count(), 0)

    def test_duplicate_transfer_submission_moves_money_once(self):
        token = self.open_form("bank:transfer")
        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True):
            self.assert_receipt_redirect(self.transfer("100.00", token=token), "bank:transfer")
            self.assert_receipt_redirect(self.transfer("100.00", token=token), "bank:transfer", replayed=True)
        self.assertEqual(balances(self.a, self.b), [Decimal("900.00"), Decimal("600.00")])
        self.assertEqual(Transaction.objects.count(), 2)
        self.assertEqual(len(capture.events), 1)

    def test_changing_the_receiver_with_a_used_form_is_a_conflict(self):
        c = Account.objects.create(account_number="T14-C", name="Carol Tester", balance=Decimal("0.00"))
        token = self.open_form("bank:transfer")
        self.transfer("100.00", token=token)
        response = self.transfer("100.00", receiver=c, token=token)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(balances(self.a, self.b, c), [Decimal("900.00"), Decimal("600.00"), Decimal("0.00")])

    def test_dashboard_view_contains_no_balance_arithmetic(self):
        """Views must call the services; they never write Account.balance themselves."""
        import ast
        calls, attributes_written = set(), set()
        for name in ("views.py", "operations.py", "forms.py", "dashboard.py"):
            tree = ast.parse((ACCOUNT_DIR / name).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    calls.add(ast.unparse(node.func))
                if isinstance(node, (ast.Assign, ast.AugAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    attributes_written |= {t.attr for t in targets if isinstance(t, ast.Attribute)}
        self.assertNotIn("balance", attributes_written)
        writes = {c for c in calls if c.endswith((".select_for_update", ".update", ".save", ".create", ".delete"))}
        self.assertEqual(writes, {"request.session.save"})  # only the session (to get a session key), never money
        self.assertTrue({"services.deposit", "services.withdraw", "services.transfer"} <= calls)


@NO_LIVE_DELIVERY
class DashboardRollbackTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        self.client.force_login(self.make_staff())

    def test_failure_mid_transfer_rolls_everything_back_and_hides_details(self):
        token = self.open_form("bank:transfer")
        data = {"from_account": self.a.pk, "to_account": self.b.pk, "amount": "250.00", "token": token}
        real_create = Transaction.objects.create

        def create(*args, **kwargs):
            if kwargs.get("transaction_type") == Transaction.TRANSFER_IN:
                raise IntegrityError("simulated failure SECRET-DETAIL after TRANSFER_OUT")
            return real_create(*args, **kwargs)

        with CaptureEvents() as capture, self.captureOnCommitCallbacks(execute=True), \
                mock.patch.object(Transaction.objects, "create", side_effect=create), \
                self.assertLogs("account.views", level="ERROR"):
            response = self.post("bank:transfer", data)
        self.assertEqual(response.status_code, 500)
        self.assertContains(response, "nothing was changed", status_code=500)
        self.assertNotContains(response, "SECRET-DETAIL", status_code=500)
        self.assertNotContains(response, "Traceback", status_code=500)
        self.assertEqual(balances(self.a, self.b), [Decimal("1000.00"), Decimal("500.00")])
        self.assertEqual((Transaction.objects.count(), IdempotencyRecord.objects.count()), (0, 0))
        self.assertEqual(capture.events, [])

        # The key was rolled back too, so retrying the SAME form now really runs (once).
        self.assert_receipt_redirect(self.post("bank:transfer", data), "bank:transfer")
        self.assertEqual(balances(self.a, self.b), [Decimal("750.00"), Decimal("750.00")])
        self.assertEqual(Transaction.objects.count(), 2)


@NO_LIVE_DELIVERY
class ConcurrentDashboardTests(BankingPageMixin, TransactionTestCase):
    """Real simultaneous HTTP requests (one thread and one database connection each)."""

    def setUp(self):
        self.make_accounts()
        self.staff = self.make_staff()
        self.client.force_login(self.staff)

    def same_session_client(self):
        client = Client()
        client.cookies = self.client.cookies  # same login session (like two tabs of one browser)
        return client

    def parallel_posts(self, name, payloads):
        barrier = threading.Barrier(len(payloads), timeout=15)
        clients = [self.same_session_client() for _ in payloads]

        def job(client, data):
            def run():
                barrier.wait()
                return client.post(reverse(name), data).status_code
            return run

        return run_in_parallel({f"Req{i}": job(c, d) for i, (c, d) in enumerate(zip(clients, payloads))}, timeout=60)

    def test_simultaneous_duplicate_submissions_of_one_form_run_once(self):
        token = self.open_form("bank:withdrawal")
        data = {"account": self.a.pk, "amount": "300.00", "token": token}
        with CaptureEvents() as capture:
            results = self.parallel_posts("bank:withdrawal", [data] * 8)
        self.assertEqual(set(results.values()), {("ok", 302)}, results)
        self.assertEqual(balances(self.a), [Decimal("700.00")])
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(IdempotencyRecord.objects.count(), 1)
        self.assertEqual(len(capture.events), 1)

    def test_two_different_withdrawals_cannot_overdraw(self):
        payloads = [{"account": self.a.pk, "amount": "700.00", "token": self.open_form("bank:withdrawal")}
                    for _ in range(2)]
        results = self.parallel_posts("bank:withdrawal", payloads)
        self.assertEqual(sorted(r[1] for r in results.values()), [302, 409], results)
        self.assertEqual(balances(self.a), [Decimal("300.00")])
        self.assertEqual(Transaction.objects.count(), 1)

    def test_opposite_transfers_at_the_same_time_do_not_deadlock(self):
        payloads = []
        for i in range(6):
            sender, receiver = (self.a, self.b) if i % 2 == 0 else (self.b, self.a)
            payloads.append({"from_account": sender.pk, "to_account": receiver.pk, "amount": "50.00",
                             "token": self.open_form("bank:transfer")})
        results = self.parallel_posts("bank:transfer", payloads)
        self.assertEqual(set(results.values()), {("ok", 302)}, results)
        self.assertEqual(sum(balances(self.a, self.b)), Decimal("1500.00"))
        self.assertEqual(balances(self.a, self.b), [Decimal("1000.00"), Decimal("500.00")])  # 3 each way
        self.assertEqual(Transaction.objects.count(), 12)
        assert_account_reconciles(self, self.a, Decimal("1000.00"))
        assert_account_reconciles(self, self.b, Decimal("500.00"))


@NO_LIVE_DELIVERY
class BankingNavigationTests(BankingPageMixin, TestCase):

    def setUp(self):
        self.make_accounts()
        self.client.force_login(self.make_staff())

    def test_upcoming_placeholders_are_gone_for_14c_but_kept_for_later_steps(self):
        for name in BANKING_PAGES_14C + ["bank:notifications"]:  # Live Notifications delivered in Step 14E
            self.assertNotContains(self.client.get(reverse(name)), "Planned for Step")
        self.assertContains(self.client.get(reverse("bank:labs")), "Planned for Step 14F")

    def test_detail_page_highlights_accounts_in_navigation(self):
        html = self.client.get(reverse("bank:account_detail", args=[self.a.pk])).content.decode()
        self.assertRegex(html, r'class="nav-link is-active" href="%s"' % re.escape(reverse("bank:accounts")))

    def test_existing_realtime_features_are_still_wired_on_new_pages(self):
        for name in BANKING_PAGES_14C:
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn('data-ws-path="/ws/notifications/"', html)
            self.assertIn('data-chat-notify-path="/ws/chat/?mode=notify"', html)
            self.assertIn("data-sound-root", html)
            self.assertIn("/static/bank/js/app.js", html)


# ---------------------------------------------------------------------------
# Step 14C: responsive layout and form script, checked in headless Chrome
# ---------------------------------------------------------------------------

LAYOUT_HARNESS = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>layout</title>
<style>iframe{border:0;display:block}</style></head><body>
<pre id="out">PENDING</pre>
%(frames)s
<script>
const sizes = %(sizes)s;
function check(frame) {
  const doc = frame.contentDocument, root = doc.documentElement;
  const over = root.scrollWidth - root.clientWidth;
  const offenders = [];
  if (over > 1) {
    doc.querySelectorAll("body *").forEach((el) => {
      const r = el.getBoundingClientRect();
      if (r.right > root.clientWidth + 1 && offenders.length < 8) offenders.push(el.tagName + "." + (el.className.baseVal ?? el.className) + "@" + Math.round(r.right));
    });
  }
  return { page: frame.dataset.page, width: Number(frame.dataset.width), overflow: over, offenders };
}
function preview(frame) {
  const doc = frame.contentDocument, win = frame.contentWindow;
  const amount = doc.querySelector("[data-amount]");
  if (!amount) return null;
  amount.value = "250.5";
  amount.dispatchEvent(new win.Event("input"));
  const after = (doc.querySelector('[data-sum="after"]') || doc.querySelector('[data-sum="from-after"]')).textContent;
  amount.value = "999999";
  amount.dispatchEvent(new win.Event("input"));
  const warning = doc.querySelector("[data-sum-warning]");
  return { page: frame.dataset.page, after, warning: !warning.hidden,
           cents: win.BankForms.toCents("1,000"), fmt: win.BankForms.formatCents(123456789) };
}
window.addEventListener("load", () => {
  setTimeout(() => {
    const frames = [...document.querySelectorAll("iframe")];
    const layout = frames.map(check);
    const previews = frames.filter((f) => f.dataset.width === "1440").map(preview).filter(Boolean);
    document.getElementById("out").textContent = "RESULTS:" + JSON.stringify({ layout, previews });
  }, 300);
});
</script></body></html>"""


@skipUnless(find_chrome(), "Google Chrome is not installed; responsive layout check skipped")
@NO_LIVE_DELIVERY
class ResponsiveLayoutTests(BankingPageMixin, TestCase):
    """Desktop (1440), tablet (820) and mobile (390/360) widths: no horizontal overflow, working previews."""

    SIZES = [1440, 820, 390, 360]

    def setUp(self):
        self.make_accounts()
        long_name = "Maximiliana Alexandrovna Konstantinopolous-Wetherby"
        self.big = Account.objects.create(account_number="T14-LONG-NUMBER-1", name=long_name,
                                          balance=Decimal("9999999999.99"))
        self.client.force_login(self.make_staff())
        services.deposit(self.a.pk, Decimal("12.34"))

    def render_pages(self, folder):
        static_root = (ACCOUNT_DIR / "static").as_uri() + "/"
        transfer_token = self.open_form("bank:transfer")
        receipt = self.post("bank:transfer", {"from_account": self.big.pk, "to_account": self.a.pk,
                                              "amount": "0.01", "token": transfer_token})
        error = self.post("bank:withdrawal", {"account": self.b.pk, "amount": "999999.00",
                                              "token": self.open_form("bank:withdrawal")})
        pages = {
            "accounts": self.client.get(reverse("bank:accounts")),
            "detail": self.client.get(reverse("bank:account_detail", args=[self.a.pk])),
            "deposit": self.client.get(reverse("bank:deposit"), {"account": self.a.pk}),
            "withdrawal-error": error,
            "transfer-receipt": self.client.get(receipt["Location"] + f"&from={self.a.pk}&to={self.b.pk}"),
        }
        paths = {}
        for name, response in pages.items():
            self.assertIn(response.status_code, (200, 409), name)
            html = response.content.decode()
            html = re.sub(r'<script src="/static/bank/js/(app|sounds)\.js"[^>]*></script>', "", html)
            html = html.replace('"/static/', f'"{static_root}')
            path = Path(folder) / f"{name}.html"
            path.write_text(html)
            paths[name] = path
        return paths

    def test_no_horizontal_overflow_and_live_preview(self):
        with tempfile.TemporaryDirectory(prefix="layout-") as folder:
            paths = self.render_pages(folder)
            frames = "\n".join(
                f'<iframe data-page="{name}" data-width="{w}" width="{w}" height="900" src="{path.as_uri()}"></iframe>'
                for name, path in paths.items() for w in self.SIZES)
            harness = Path(folder) / "harness.html"
            harness.write_text(LAYOUT_HARNESS % {"frames": frames, "sizes": json.dumps(self.SIZES)})
            results, tail = run_browser_harness(harness)
        self.assertIsNotNone(results, tail)
        self.assertEqual(len(results["layout"]), len(paths) * len(self.SIZES))
        for item in results["layout"]:
            self.assertLessEqual(item["overflow"], 1, item)
        previews = {p["page"]: p for p in results["previews"]}
        self.assertEqual(previews["deposit"]["after"], "1,262.85")       # 1,012.35 + 250.50
        self.assertFalse(previews["deposit"]["warning"])                # deposits never warn
        self.assertEqual(previews["withdrawal-error"]["after"], "249.50")  # re-rendered form keeps account B (500.00)
        self.assertTrue(previews["withdrawal-error"]["warning"])          # 999,999 > available balance
        self.assertEqual(previews["transfer-receipt"]["after"], "761.85")  # 1,012.35 - 250.50
        self.assertTrue(previews["transfer-receipt"]["warning"])        # 999,999 > sender balance
        self.assertIsNone(previews["deposit"]["cents"])                 # "1,000" is not accepted
        self.assertEqual(previews["deposit"]["fmt"], "1,234,567.89")



# ---------------------------------------------------------------------------
# Step 14D: Transaction History (read-only)
# All data is created in the isolated TEST database; real accounts are never touched.
# ---------------------------------------------------------------------------

from datetime import timedelta as _td

from . import history

HISTORY_URL = "bank:transactions"


def set_created(row_or_pk, when):
    pk = getattr(row_or_pk, "pk", row_or_pk)
    Transaction.objects.filter(pk=pk).update(created_at=when)


def latest_rows(n):
    return list(Transaction.objects.order_by("-pk")[:n])[::-1]


class HistoryDataMixin(BankingPageMixin):
    """A, B, C accounts and one of each operation, at known times (newest last)."""

    def build(self):
        self.client.force_login(self.make_staff("hist_staff"))
        self.a = Account.objects.create(account_number="H-ACC-A", name="Hannah Archer", balance=Decimal("1000.00"))
        self.b = Account.objects.create(account_number="H-ACC-B", name="Ben Brooks", balance=Decimal("500.00"))
        self.c = Account.objects.create(account_number="H-ACC-C", name="Cleo <b>Clark</b>", balance=Decimal("0.00"))
        now = timezone.now()
        self.now = now
        services.deposit(self.a.pk, Decimal("200.00"))
        self.dep = latest_rows(1)[0]
        set_created(self.dep, now - _td(days=40))
        services.withdraw(self.a.pk, Decimal("50.00"))
        self.wd = latest_rows(1)[0]
        set_created(self.wd, now - _td(days=10))
        services.transfer(self.a.pk, self.b.pk, Decimal("300.00"), idempotency_key="hist-linked-1")
        self.lout, self.lin = latest_rows(2)
        for row in (self.lout, self.lin):
            set_created(row, now - _td(days=3))
        services.transfer(self.b.pk, self.c.pk, Decimal("25.00"))  # no key: rows have NO stored link
        self.uout, self.uin = latest_rows(2)
        for row in (self.uout, self.uin):
            set_created(row, now - _td(minutes=5))

    def get(self, **params):
        return self.client.get(reverse(HISTORY_URL), params)

    def refs(self, response):
        return [r["reference"] for r in response.context["rows"]]


class HistoryPageTests(HistoryDataMixin, TestCase):

    def setUp(self):
        self.build()

    def test_page_replaces_placeholder_and_lists_newest_first(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Planned for Step")
        expected = [operations.transaction_reference(r) for r in (self.uin, self.uout, self.lin, self.lout, self.wd, self.dep)]
        self.assertEqual(self.refs(response), expected)
        self.assertContains(response, "All dates and times are in UTC")

    def test_rows_show_all_columns_signs_and_detail_links(self):
        html = self.get().content.decode()
        for row in (self.dep, self.wd, self.lout, self.lin):
            self.assertIn(operations.transaction_reference(row), html)
            self.assertIn(f'href="{reverse("bank:transaction_detail", args=[row.pk])}"', html)
        self.assertIn("+200.00", html)       # deposit: money in
        self.assertIn("−50.00", html)        # withdrawal: money out
        self.assertIn("−300.00", html)       # transfer out
        self.assertIn("+300.00", html)       # transfer in
        for label in ("Deposit", "Withdrawal", "Transfer In", "Transfer Out"):
            self.assertIn(label, html)
        self.assertIn("Hannah Archer", html)
        self.assertIn("Cleo &lt;b&gt;Clark&lt;/b&gt;", html)  # holder names are escaped
        self.assertNotIn("<b>Clark</b>", html)
        self.assertIn("Balance after", html)

    def test_summary_counts_each_transfer_once(self):
        summary = self.get().context["summary"]
        self.assertEqual(summary["records"], 6)
        self.assertEqual(summary["deposits"], {"count": 1, "amount": Decimal("200.00")})
        self.assertEqual(summary["withdrawals"], {"count": 1, "amount": Decimal("50.00")})
        self.assertEqual(summary["transfers"]["count"], 2)              # 2 transfers, 4 records
        self.assertEqual(summary["transfers"]["records"], 4)
        self.assertEqual(summary["transfers"]["amount"], Decimal("325.00"))
        self.assertEqual(summary["operations"], 4)
        # identical to the Overview's own transfer total
        overview = dashboard.financial_summary()["transfers"]
        self.assertEqual((overview["count"], overview["amount"]), (2, Decimal("325.00")))
        html = self.get().content.decode()
        self.assertIn("2 operations · 4 records (each transfer counted once)", html)
        self.assertIn("All records", html)

    def test_account_filter_counts_a_linked_transfer_once_from_either_side(self):
        response = self.get(account=self.b.pk)
        self.assertEqual(set(self.refs(response)), {operations.transaction_reference(r) for r in (self.lin, self.uout)})
        summary = response.context["summary"]
        # B received the linked transfer (only its IN row matches) and sent the unlinked one (OUT row)
        self.assertEqual((summary["transfers"]["count"], summary["transfers"]["records"]), (2, 2))
        self.assertEqual(summary["transfers"]["amount"], Decimal("325.00"))

    def test_unlinked_incoming_rows_are_not_guessed_or_double_counted(self):
        response = self.get(account=self.c.pk)
        summary = response.context["summary"]
        self.assertEqual(self.refs(response), [operations.transaction_reference(self.uin)])
        self.assertEqual((summary["transfers"]["count"], summary["transfers"]["records"]), (0, 1))
        self.assertEqual(summary["transfers"]["unlinked_in"], 1)
        self.assertContains(response, "without a stored link to the sending side is not counted")

    def test_type_filters(self):
        cases = {Transaction.DEPOSIT: [self.dep], Transaction.WITHDRAWAL: [self.wd],
                 Transaction.TRANSFER_IN: [self.uin, self.lin], Transaction.TRANSFER_OUT: [self.uout, self.lout]}
        for value, rows in cases.items():
            response = self.get(type=value)
            self.assertEqual(self.refs(response), [operations.transaction_reference(r) for r in rows], value)
            self.assertContains(response, "Filtered")
        out = self.get(type=Transaction.TRANSFER_OUT).context["summary"]["transfers"]
        self.assertEqual((out["count"], out["records"], out["amount"]), (2, 2, Decimal("325.00")))

    def test_search_by_reference_account_number_and_holder(self):
        ref = operations.transaction_reference(self.wd)
        for query in (ref, ref.lower(), f"TXN{self.wd.pk}", str(self.wd.pk), f"  {ref}  "):
            self.assertIn(ref, self.refs(self.get(q=query)), query)
        self.assertEqual(self.refs(self.get(q=ref)), [ref])
        by_number = self.refs(self.get(q="h-acc-c"))
        self.assertEqual(by_number, [operations.transaction_reference(self.uin)])
        by_name = self.refs(self.get(q="brooks"))
        self.assertEqual(set(by_name), {operations.transaction_reference(r) for r in (self.lin, self.uout)})
        self.assertEqual(self.refs(self.get(q="TXN-999999999")), [])

    def test_search_input_is_escaped_and_length_limited(self):
        response = self.get(q='"><script>alert(1)</script>')
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "No transactions match these filters")
        response = self.get(q="x" * 101)
        self.assertContains(response, "at most 100 characters")
        self.assertEqual(len(response.context["rows"]), 6)  # the invalid search is ignored, not guessed

    def test_combined_filters_and_scope_label(self):
        response = self.get(q="Archer", type=Transaction.TRANSFER_OUT, period="7d")
        self.assertEqual(self.refs(response), [operations.transaction_reference(self.lout)])
        self.assertContains(response, "Transfer Out")
        self.assertContains(response, "Last 7 days")
        self.assertContains(response, "search “Archer”")

    def test_preset_periods(self):
        today = timezone.localdate()
        for period in ("today", "7d", "30d", "month"):
            first, last = history.date_range({"period": period}, today)
            expected = {operations.transaction_reference(r) for r in Transaction.objects.all()
                        if first <= r.created_at.date() <= last}
            self.assertEqual(set(self.refs(self.get(period=period))), expected, period)
        self.assertEqual(history.date_range({"period": "7d"}, today), (today - _td(days=6), today))
        self.assertEqual(history.date_range({"period": "30d"}, today), (today - _td(days=29), today))
        self.assertEqual(history.date_range({"period": "month"}, today)[0].day, 1)
        self.assertIn(operations.transaction_reference(self.lout), self.refs(self.get(period="7d")))
        self.assertNotIn(operations.transaction_reference(self.wd), self.refs(self.get(period="7d")))
        self.assertIn(operations.transaction_reference(self.wd), self.refs(self.get(period="30d")))
        self.assertNotIn(operations.transaction_reference(self.dep), self.refs(self.get(period="30d")))

    def test_custom_date_range_is_inclusive_utc_days(self):
        day = timezone.localdate() - _td(days=10)
        start_of_day = timezone.make_aware(datetime.combine(day, datetime.min.time()))
        set_created(self.wd, start_of_day)                       # first second of the day
        set_created(self.dep, start_of_day + _td(days=1) - _td(microseconds=1))  # last instant of the same day
        response = self.get(start=day.isoformat(), end=day.isoformat(), period="custom")
        self.assertEqual(set(self.refs(response)), {operations.transaction_reference(r) for r in (self.wd, self.dep)})
        response = self.get(start=(day + _td(days=1)).isoformat())   # dates alone imply a custom range
        self.assertNotIn(operations.transaction_reference(self.wd), self.refs(response))
        response = self.get(end=(day - _td(days=1)).isoformat())
        self.assertEqual(self.refs(response), [])
        self.assertContains(response, "up to")

    def test_invalid_filters_are_reported_and_ignored(self):
        today = timezone.localdate()
        cases = [
            ({"start": today.isoformat(), "end": (today - _td(days=1)).isoformat()}, "end date must be on or after"),
            ({"start": "2026-13-45"}, "valid start date"),
            ({"end": "not-a-date"}, "valid end date"),
            ({"start": (today + _td(days=1)).isoformat()}, "and today"),
            ({"start": "1999-12-31"}, "between"),
            ({"period": "7d", "start": today.isoformat()}, "either a preset period or custom dates"),
            ({"period": "custom"}, "for a custom range"),
            ({"period": "forever"}, "valid period"),
            ({"type": "REFUND"}, "valid transaction type"),
            ({"account": "999999"}, "valid account"),
            ({"account": "abc"}, "valid account"),
        ]
        for params, message in cases:
            response = self.get(**params)
            self.assertEqual(response.status_code, 200, params)
            self.assertContains(response, message)
            self.assertContains(response, "have been ignored")
            self.assertContains(response, 'aria-invalid="true"')
        # a bad field does not drop the valid ones
        response = self.get(type=Transaction.DEPOSIT, account="999999")
        self.assertEqual(self.refs(response), [operations.transaction_reference(self.dep)])

    def test_empty_states(self):
        self.assertContains(self.get(q="no-such-thing"), "No transactions match these filters")
        Transaction.objects.all().delete()
        IdempotencyRecord.objects.all().delete()
        response = self.get()
        self.assertContains(response, "No transactions yet")
        self.assertEqual(response.context["summary"]["records"], 0)
        self.assertEqual(response.context["summary"]["transfers"]["amount"], Decimal("0.00"))

    def test_deterministic_order_for_identical_timestamps(self):
        same = self.now - _td(days=2)
        for row in (self.dep, self.wd):
            set_created(row, same)
        refs = self.refs(self.get(period="7d"))
        self.assertLess(refs.index(operations.transaction_reference(self.wd)),
                        refs.index(operations.transaction_reference(self.dep)))  # same time: higher id first


class HistoryPaginationTests(HistoryDataMixin, TestCase):

    def setUp(self):
        self.build()
        for _ in range(39):
            services.deposit(self.a.pk, Decimal("1.00"))  # 6 + 39 = 45 records -> 3 pages of 20

    def test_pages_of_twenty_with_count_and_controls(self):
        response = self.get()
        self.assertEqual(len(response.context["rows"]), history.PAGE_SIZE)
        self.assertContains(response, "Showing 1–20 of 45 matching records")
        self.assertContains(response, "Page 1 of 3")
        self.assertContains(response, 'rel="next"')
        self.assertContains(response, 'aria-current="page">1<')
        page3 = self.get(page=3)
        self.assertEqual(len(page3.context["rows"]), 5)
        self.assertContains(page3, "Showing 41–45 of 45")
        self.assertContains(page3, 'rel="prev"')
        all_refs = self.refs(self.get()) + self.refs(self.get(page=2)) + self.refs(page3)
        self.assertEqual(len(set(all_refs)), 45)  # no row repeated or skipped

    def test_invalid_and_out_of_range_pages(self):
        self.assertEqual(self.get(page="abc").context["page_obj"].number, 1)
        self.assertEqual(self.get(page="-4").context["page_obj"].number, 3)   # Django: negative -> last
        self.assertEqual(self.get(page="999").context["page_obj"].number, 3)

    def test_filters_are_preserved_in_pagination_links(self):
        response = self.get(type=Transaction.DEPOSIT, q="Archer", page=1)
        self.assertEqual(response.context["paginator"].count, 40)
        html = response.content.decode()
        self.assertIn("?q=Archer&amp;type=DEPOSIT&amp;page=2", html)
        self.assertNotIn("csrfmiddlewaretoken=", html.split("pagination")[-1])

    def test_unknown_parameters_are_not_copied_into_links(self):
        html = self.get(type=Transaction.DEPOSIT, evil="<x>", page=1).content.decode()
        self.assertIn("?type=DEPOSIT&amp;page=2", html)
        self.assertNotIn("evil", html)

    def test_query_count_does_not_grow_with_rows(self):
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(self.get(type=Transaction.WITHDRAWAL).context["paginator"].count, 1)
        with CaptureQueriesContext(connection) as large:
            self.assertEqual(self.get(type=Transaction.DEPOSIT).context["paginator"].count, 40)
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))
        self.assertLessEqual(len(large.captured_queries), 12)
        selects = [q["sql"] for q in large.captured_queries if 'FROM "account_transaction"' in q["sql"]
                   and "LIMIT 20" in q["sql"]]
        self.assertEqual(len(selects), 1)
        self.assertIn('INNER JOIN "account_account"', selects[0])  # select_related: no N+1


class TransactionDetailTests(HistoryDataMixin, TestCase):

    def setUp(self):
        self.build()

    def detail(self, row):
        return self.client.get(reverse("bank:transaction_detail", args=[row.pk]))

    def test_detail_shows_every_field(self):
        response = self.detail(self.wd)
        html = response.content.decode()
        for text in (operations.transaction_reference(self.wd), "Withdrawal", "Hannah Archer", "H-ACC-A",
                     "50.00", f"{self.wd.balance_after:,.2f}", "UTC", "money out"):
            self.assertIn(text, html)
        self.assertNotIn("Related transfer record", html)  # deposits/withdrawals have no other side

    def test_linked_transfer_shows_its_related_record_both_ways(self):
        for row, other in ((self.lout, self.lin), (self.lin, self.lout)):
            response = self.detail(row)
            self.assertEqual(response.context["related"]["pk"], other.pk)
            self.assertContains(response, f'href="{reverse("bank:transaction_detail", args=[other.pk])}"')
            self.assertContains(response, operations.transaction_reference(other))

    def test_unlinked_transfer_does_not_guess_the_related_record(self):
        for row in (self.uout, self.uin):
            response = self.detail(row)
            self.assertIsNone(response.context["related"])
            self.assertContains(response, "Not available")
            other = self.uin if row is self.uout else self.uout
            self.assertNotContains(response, operations.transaction_reference(other))

    def test_no_internal_metadata_is_exposed(self):
        response = self.detail(self.lout)
        html = response.content.decode()
        self.assertNotIn("hist-linked-1", html)
        self.assertNotIn(str(self.lout.idempotency_record_id) + "</", html)
        self.assertNotIn("idempotency_record", html)
        self.assertNotIn(self.client.session.session_key, html)

    def test_unknown_transaction_is_404(self):
        self.assertEqual(self.client.get(reverse("bank:transaction_detail", args=[99999999])).status_code, 404)


class HistorySecurityTests(HistoryDataMixin, TestCase):

    def setUp(self):
        self.build()
        self.detail_url = reverse("bank:transaction_detail", args=[self.dep.pk])

    def test_anonymous_redirect_and_non_staff_403(self):
        anonymous = Client()
        for url in (reverse(HISTORY_URL), self.detail_url):
            self.assertRedirects(anonymous.get(url), f"{reverse('bank:login')}?next={url}", fetch_redirect_response=False)
        customer = Client()
        customer.force_login(get_user_model().objects.create_user("hist_customer", password=None))
        for url in (reverse(HISTORY_URL), self.detail_url):
            response = customer.get(url)
            self.assertEqual(response.status_code, 403)
            self.assertNotContains(response, "Hannah Archer", status_code=403)
            self.assertNotContains(response, operations.transaction_reference(self.dep), status_code=403)

    def test_history_endpoints_are_read_only(self):
        before = [(t.pk, t.amount, t.balance_after, t.created_at) for t in Transaction.objects.order_by("pk")]
        for url in (reverse(HISTORY_URL), self.detail_url):
            for method in ("post", "put", "patch", "delete"):
                self.assertEqual(getattr(self.client, method)(url).status_code, 405, (url, method))
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.make_staff("hist_csrf"))
        self.assertEqual(csrf_client.post(reverse(HISTORY_URL)).status_code, 403)  # CSRF still first
        for url in (reverse(HISTORY_URL), self.detail_url):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url, {"q": "Archer", "period": "30d"}).status_code, 200)
            writes = [q["sql"] for q in queries.captured_queries
                      if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                      and "django_session" not in q["sql"]]
            self.assertEqual(writes, [], url)
        self.assertEqual(before, [(t.pk, t.amount, t.balance_after, t.created_at) for t in Transaction.objects.order_by("pk")])

    def test_history_module_never_writes(self):
        import ast
        tree = ast.parse((ACCOUNT_DIR / "history.py").read_text())
        calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        orm_writes = {c for c in calls if c.endswith((".save", ".create", ".delete", ".select_for_update", ".bulk_create",
                                                         ".bulk_update", ".get_or_create", ".update_or_create"))
                      or (c.endswith(".update") and ("objects" in c or "queryset" in c))}
        self.assertEqual(orm_writes, set())

    def test_no_edit_or_delete_controls(self):
        for html in (self.get().content.decode(), self.client.get(self.detail_url).content.decode()):
            self.assertEqual(html.count('method="post"'), 1)  # only the sidebar logout form
            self.assertIn('method="post" action="/logout/"', html)
            self.assertNotRegex(html, r"(?i)>\s*(edit|delete)\b")


class HistoryIntegrationTests(HistoryDataMixin, TestCase):

    def setUp(self):
        self.build()

    def test_overview_view_all_links_to_history(self):
        self.assertContains(self.client.get(reverse("bank:overview")), f'href="{reverse(HISTORY_URL)}"')

    def test_account_details_link_to_filtered_history_and_details(self):
        response = self.client.get(reverse("bank:account_detail", args=[self.b.pk]))
        self.assertContains(response, f'href="{reverse(HISTORY_URL)}?account={self.b.pk}"')
        self.assertContains(response, f'href="{reverse("bank:transaction_detail", args=[self.lin.pk])}"')
        rows = self.get(account=self.b.pk).context["rows"]
        self.assertTrue(rows and all(r["account_number"] == "H-ACC-B" for r in rows))

    def test_receipt_pages_still_work(self):
        token = self.open_form("bank:deposit")
        response = self.post("bank:deposit", {"account": self.a.pk, "amount": "5.00", "token": token})
        self.assertContains(self.client.get(response["Location"]), "Deposit successful")
        newest = self.get().context["rows"][0]
        self.assertEqual(newest["type"], Transaction.DEPOSIT)

    def test_navigation_marks_history_active_on_both_pages(self):
        for url in (reverse(HISTORY_URL), reverse("bank:transaction_detail", args=[self.dep.pk])):
            html = self.client.get(url).content.decode()
            self.assertIn(f'class="nav-link is-active" href="{reverse(HISTORY_URL)}"', html)


@skipUnless(find_chrome(), "Google Chrome is not installed; responsive layout check skipped")
class HistoryResponsiveLayoutTests(HistoryDataMixin, TestCase):
    """One headless Chrome run: history list, filtered page with errors and a detail page at 4 widths."""

    SIZES = [1440, 820, 390, 360]

    def setUp(self):
        self.build()
        long = Account.objects.create(account_number="H-LONG-ACCT-NUM-0001",
                                      name="Maximiliana Alexandrovna Konstantinopolous-Wetherby", balance=Decimal("0.00"))
        for _ in range(22):
            services.deposit(long.pk, Decimal("9999999.99"))

    def test_no_horizontal_overflow(self):
        static_root = (ACCOUNT_DIR / "static").as_uri() + "/"
        pages = {
            "history": self.get(),
            "history-errors": self.get(start="bad", type="NOPE", q="Konstantinopolous"),
            "detail": self.client.get(reverse("bank:transaction_detail", args=[self.lin.pk])),
        }
        with tempfile.TemporaryDirectory(prefix="history-layout-") as folder:
            paths = {}
            for name, response in pages.items():
                self.assertEqual(response.status_code, 200, name)
                html = re.sub(r'<script src="/static/bank/js/(app|sounds)\.js"[^>]*></script>', "", response.content.decode())
                path = Path(folder) / f"{name}.html"
                path.write_text(html.replace('"/static/', f'"{static_root}'))
                paths[name] = path
            frames = "\n".join(f'<iframe data-page="{n}" data-width="{w}" width="{w}" height="900" src="{p.as_uri()}"></iframe>'
                               for n, p in paths.items() for w in self.SIZES)
            harness = Path(folder) / "harness.html"
            harness.write_text(LAYOUT_HARNESS % {"frames": frames, "sizes": json.dumps(self.SIZES)})
            results, tail = run_browser_harness(harness)
        self.assertIsNotNone(results, tail)
        self.assertEqual(len(results["layout"]), len(paths) * len(self.SIZES))
        for item in results["layout"]:
            self.assertLessEqual(item["overflow"], 1, item)



# ---------------------------------------------------------------------------
# Step 14E: live notifications, notification bell, toasts and real-time synchronization
#
# All data lives in the isolated TEST database; WebSocket tests use the isolated Redis
# prefix through WebSocketIsolationMixin. The real ACC001 / ACC002 accounts are never touched.
# ---------------------------------------------------------------------------

LIVE_JS = ACCOUNT_DIR / "static" / "bank" / "js" / "live.js"
APP_JS = ACCOUNT_DIR / "static" / "bank" / "js" / "app.js"
BANKING_JS = ACCOUNT_DIR / "static" / "bank" / "js" / "banking.js"
LIVE_HARNESS = ACCOUNT_DIR / "js_tests" / "live_harness.html"
DEPOSIT_KEYS = SAFE_EVENT_KEYS | {"account"}
TRANSFER_KEYS = SAFE_EVENT_KEYS | {"related_reference", "from_account", "to_account"}


class LiveDataMixin(BankingPageMixin):
    """Two test accounts with one deposit, one withdrawal and one transfer (4 rows, 3 operations)."""

    def build(self):
        self.make_accounts()
        services.deposit(self.a.pk, Decimal("100.00"), idempotency_key="live-d")
        services.withdraw(self.b.pk, Decimal("50.00"), idempotency_key="live-w")
        services.transfer(self.a.pk, self.b.pk, Decimal("200.00"), idempotency_key="live-t")
        self.a.refresh_from_db()
        self.b.refresh_from_db()

    def snapshot(self, **params):
        return self.client.get(reverse("bank:live_snapshot"), params)


@NO_LIVE_DELIVERY
class LiveSnapshotApiTests(LiveDataMixin, TestCase):

    def setUp(self):
        self.build()
        self.staff = self.make_staff()
        self.client.force_login(self.staff)

    def test_returns_authoritative_figures_and_counts_each_transfer_once(self):
        response = self.snapshot()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        data = response.json()
        self.assertEqual(self.a.balance, Decimal("900.00"))
        self.assertEqual(self.b.balance, Decimal("650.00"))
        self.assertEqual(data["summary"], {
            "account_count": 2, "total_balance": "1,550.00", "transaction_records": 4,
            "deposits": {"count": 1, "amount": "100.00"}, "withdrawals": {"count": 1, "amount": "50.00"},
            "transfers": {"count": 1, "amount": "200.00"},  # two rows, ONE transfer
        })
        self.assertEqual(data["latest_transaction_id"], Transaction.objects.latest("pk").pk)
        self.assertEqual(data["accounts"], [
            {"id": self.a.pk, "balance": "900.00", "balance_display": "900.00", "transaction_count": 2},
            {"id": self.b.pk, "balance": "650.00", "balance_display": "650.00", "transaction_count": 2},
        ])
        newest = Transaction.objects.order_by("-created_at", "-pk")
        self.assertEqual([r["reference"] for r in data["recent"]], [f"TXN-{t.pk:06d}" for t in newest])
        first = data["recent"][0]
        self.assertEqual(set(first), {"pk", "reference", "url", "account_number", "type", "type_label", "direction",
                                      "amount", "balance_after", "created_at", "created_label"})
        self.assertEqual(first["url"], reverse("bank:transaction_detail", args=[first["pk"]]))
        self.assertTrue(first["created_label"].endswith(" UTC"))
        self.assertNotIn("account", data)

    def test_matches_the_overview_page(self):
        summary = dashboard.financial_summary()
        data = self.snapshot().json()["summary"]
        self.assertEqual(data["total_balance"], f"{summary['total_balance']:,.2f}")
        self.assertEqual(data["transfers"]["count"], summary["transfers"]["count"])
        self.assertEqual(data["deposits"]["amount"], f"{summary['deposits']['amount']:,.2f}")

    def test_account_scope_has_only_that_accounts_rows(self):
        for _ in range(12):
            services.deposit(self.b.pk, Decimal("1.00"))
        data = self.snapshot(account=self.b.pk).json()
        self.assertEqual(data["account"]["id"], self.b.pk)
        self.assertEqual(data["account"]["transaction_count"], 14)
        self.assertEqual(len(data["account"]["recent"]), 10)  # same limit as the account page
        self.assertTrue(all(r["account_number"] == "T14-B" for r in data["account"]["recent"]))
        self.assertEqual(data["account"]["balance"], "662.00")

    def test_never_exposes_names_keys_or_tokens(self):
        body = self.snapshot(account=self.a.pk).content.decode()
        for secret in ("Alice Tester", "Bob Tester", "live-d", "live-t", "idempotency", "fingerprint", "sessionid", "csrf"):
            self.assertNotIn(secret, body)

    def test_is_read_only_consistent_and_query_count_does_not_grow(self):
        with CaptureQueriesContext(connection) as small:
            self.snapshot()
        for _ in range(30):
            services.deposit(self.a.pk, Decimal("1.00"))
        with CaptureQueriesContext(connection) as large:
            self.snapshot(account=self.a.pk)
        writes = [q["sql"] for q in large.captured_queries
                  if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) and "django_session" not in q["sql"]]
        self.assertEqual(writes, [])
        self.assertLessEqual(len(large), len(small) + 1)  # +1: the account's own recent rows

    def test_not_cacheable(self):
        response = self.snapshot()
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])

    def test_access_rules_and_methods(self):
        self.client.logout()
        response = self.snapshot()
        self.assertEqual((response.status_code, response.json()), (401, {"error": "Authentication required."}))
        customer = get_user_model().objects.create_user("live_customer", password=None, is_staff=False)
        self.client.force_login(customer)
        self.assertEqual(self.snapshot().status_code, 403)
        self.assertNotIn("1,550.00", self.snapshot().content.decode())
        self.client.force_login(self.staff)
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client, method)(reverse("bank:live_snapshot"))
            self.assertEqual(response.status_code, 405, method)
            self.assertEqual(response["Allow"], "GET")
        self.assertEqual(Transaction.objects.count(), 4)          # none of those calls changed anything
        self.a.refresh_from_db()
        self.assertEqual(self.a.balance, Decimal("900.00"))

    def test_rejects_bad_parameters(self):
        for params in ({"account": "abc"}, {"account": "0"}, {"account": "-1"}, {"account": "1.5"},
                       {"account": "9" * 13}, {"account": ["1", "2"]}, {"other": "1"}):
            self.assertEqual(self.snapshot(**params).status_code, 400, params)
        self.assertEqual(self.snapshot(account=999999).status_code, 404)


@NO_LIVE_DELIVERY
class LiveNotificationsPageTests(LiveDataMixin, TestCase):

    def setUp(self):
        self.build()
        self.client.force_login(self.make_staff())

    def test_real_page_replaces_the_placeholder(self):
        html = self.client.get(reverse("bank:notifications")).content.decode()
        self.assertNotIn("Planned for Step", html)
        for hook in ("data-live-status", "data-ws-retry", 'data-live-count="total"', 'data-live-count="deposit"',
                     'data-live-count="withdrawal"', 'data-live-count="transfer"', 'data-live-count="unread"',
                     'data-feed-filter="all"', 'data-feed-filter="deposit"', 'data-feed-filter="withdrawal"',
                     'data-feed-filter="transfer"', "data-feed-mark-all", "data-feed-clear", "data-clear-dialog",
                     "data-feed-list", "data-feed-empty", "data-feed-filtered-empty"):
            self.assertIn(hook, html, hook)
        self.assertIn("Live notifications are not transaction history", html)
        self.assertIn(reverse("bank:transactions"), html)

    def test_never_presents_stored_transactions_as_delivered_notifications(self):
        html = self.client.get(reverse("bank:notifications")).content.decode()
        self.assertNotIn("TXN-", html)
        self.assertNotIn("Alice Tester", html)

    def test_page_is_read_only_and_protected(self):
        self.assertEqual(self.client.post(reverse("bank:notifications")).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("bank:notifications")).status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("live_cust2", password=None))
        response = self.client.get(reverse("bank:notifications"))
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, "data-feed-list", status_code=403)
        self.assertNotContains(response, "data-bell-root", status_code=403)
        self.assertNotContains(response, "live.js", status_code=403)

    def test_bell_toasts_and_live_client_on_every_dashboard_page(self):
        for name in DASHBOARD_PAGES:
            html = self.client.get(reverse(name)).content.decode()
            for hook in ('data-bell-toggle aria-controls="bell-panel" aria-expanded="false"', "data-bell-badge",
                         'id="bell-panel"', "data-bell-mark-all", f'href="{reverse("bank:notifications")}"',
                         "View all notifications", "data-toast-region", 'aria-live="polite"',
                         f'data-live-url="{reverse("bank:live_snapshot")}"', "data-live-owner="):
                self.assertIn(hook, html, f"{name}: {hook}")
            self.assertLess(html.index("bank/js/sounds.js"), html.index("bank/js/live.js"), name)
            self.assertLess(html.index("bank/js/live.js"), html.index("bank/js/app.js"), name)
            # existing top bar pieces are preserved
            for kept in ("data-sound-root", "data-ws-status", 'class="user-chip"'):
                self.assertIn(kept, html, f"{name}: {kept}")

    def test_login_page_has_no_live_client(self):
        self.client.logout()
        html = self.client.get(reverse("bank:login")).content.decode()
        for hook in ("live.js", "data-bell-root", "data-toast-region", "data-live-url"):
            self.assertNotIn(hook, html)

    def test_pages_carry_synchronization_hooks(self):
        overview = self.client.get(reverse("bank:overview")).content.decode()
        for path in ("summary.account_count", "summary.deposits.amount", "summary.deposits.count",
                     "summary.withdrawals.amount", "summary.withdrawals.count", "summary.transfers.amount",
                     "summary.transfers.count"):
            self.assertIn(f'data-live-text="{path}"', overview)
        self.assertIn('data-live-recent="overview"', overview)
        accounts = self.client.get(reverse("bank:accounts")).content.decode()
        self.assertIn(f'data-live-account-card="{self.a.pk}"', accounts)
        detail = self.client.get(reverse("bank:account_detail", args=[self.a.pk])).content.decode()
        self.assertIn(f'data-live-account-scope="{self.a.pk}"', detail)
        self.assertIn('data-live-recent="account"', detail)
        history_html = self.client.get(reverse("bank:transactions"), {"type": "DEPOSIT"}).content.decode()
        self.assertIn('data-live-region="history-summary"', history_html)
        self.assertIn('data-live-region="history-results"', history_html)
        self.assertLess(history_html.index("data-history-form"), history_html.index('data-live-region="history-summary"'))

    def test_client_sources_are_safe(self):
        sinks = r"\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\(|document\.write\(|\beval\(|new Function\(|document\.cookie"
        for path in (LIVE_JS, APP_JS, BANKING_JS):
            self.assertEqual(re.findall(sinks, path.read_text()), [], path.name)
        live = LIVE_JS.read_text()
        self.assertIn("sessionStorage", live)
        self.assertNotIn("localStorage", live)                 # nothing persistent
        for forbidden in ("requestSubmit", ".submit(", 'method: "POST"', "XMLHttpRequest"):
            self.assertNotIn(forbidden, live, forbidden)       # never submits or repeats an operation
        self.assertEqual(set(re.findall(r"https?://[^\"'\s]+", live)), {"http://www.w3.org/2000/svg"})  # SVG namespace only
        self.assertNotIn("/ws/", live)                          # no second socket: app.js owns the connection


class LiveEventContractTests(LiveDataMixin, TransactionTestCase):
    """What the dashboard operations publish (TransactionTestCase: real commits and rollbacks)."""

    def setUp(self):
        self.make_accounts()
        self.client.force_login(self.make_staff())

    def assert_private(self, event, keys):
        self.assertEqual(set(event), keys)
        dumped = json.dumps(event)
        for secret in ("Alice Tester", "Bob Tester", "T14-A", "T14-B", "balance", "web:", "token"):
            self.assertNotIn(secret, dumped)

    def test_each_dashboard_operation_publishes_exactly_one_safe_event(self):
        with CaptureEvents() as capture:
            self.post("bank:deposit", {"account": self.a.pk, "amount": "10.00", "token": self.open_form("bank:deposit")})
            self.post("bank:withdrawal", {"account": self.a.pk, "amount": "5.00", "token": self.open_form("bank:withdrawal")})
            self.post("bank:transfer", {"from_account": self.a.pk, "to_account": self.b.pk, "amount": "7.00",
                                        "token": self.open_form("bank:transfer")})
        self.assertEqual([e["type"] for e in capture.events],
                         [notifications.DEPOSIT_SUCCESS, notifications.WITHDRAWAL_SUCCESS, notifications.TRANSFER_SUCCESS])
        self.assert_private(capture.events[0], DEPOSIT_KEYS)
        self.assert_private(capture.events[1], DEPOSIT_KEYS)
        self.assert_private(capture.events[2], TRANSFER_KEYS)       # ONE event for two transfer rows
        self.assertEqual(Transaction.objects.filter(transaction_type__startswith="TRANSFER").count(), 2)
        self.assertEqual((capture.events[2]["from_account"], capture.events[2]["to_account"]), ("****14-A", "****14-B"))
        self.assertTrue(all(e["success"] is True for e in capture.events))

    def test_no_event_for_replays_failures_or_rollbacks(self):
        token = self.open_form("bank:deposit")
        data = {"account": self.a.pk, "amount": "10.00", "token": token}
        with CaptureEvents() as capture:
            self.assert_receipt_redirect(self.post("bank:deposit", data), "bank:deposit")
            self.assert_receipt_redirect(self.post("bank:deposit", data), "bank:deposit", replayed=True)  # replay
            failed = self.post("bank:withdrawal", {"account": self.b.pk, "amount": "999999.00",
                                                   "token": self.open_form("bank:withdrawal")})
            self.assertEqual(failed.status_code, 409)
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    services.deposit(self.b.pk, Decimal("3.00"))
                    raise RuntimeError("forced rollback")
        self.assertEqual(len(capture.events), 1)
        self.assertEqual(Transaction.objects.count(), 1)


class LiveSnapshotConsistencyTests(LiveDataMixin, TransactionTestCase):
    """Outside a test transaction the endpoint opens its own READ ONLY, REPEATABLE READ transaction."""

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL-specific isolation level")
    def test_one_read_only_repeatable_read_snapshot(self):
        self.build()
        self.client.force_login(self.make_staff())
        with CaptureQueriesContext(connection) as queries:
            response = self.snapshot(account=self.a.pk)
        self.assertEqual(response.status_code, 200)
        sql = [q["sql"] for q in queries.captured_queries]
        start = next(i for i, q in enumerate(sql) if "REPEATABLE READ READ ONLY" in q)
        self.assertTrue(any("FROM \"account_transaction\"" in q for q in sql[start + 1:]))  # the data reads follow it
        self.assertEqual(response.json()["summary"]["total_balance"], "1,550.00")


class LiveRedisFailureTests(LiveDataMixin, TransactionTestCase):

    def test_banking_succeeds_and_live_refresh_still_works_when_redis_is_down(self):
        self.make_accounts()
        self.client.force_login(self.make_staff())
        with mock.patch.object(notifications, "get_channel_layer", side_effect=ConnectionError("redis down")):
            with self.assertLogs("account.notifications", "WARNING") as logs:
                response = self.post("bank:deposit", {"account": self.a.pk, "amount": "25.00",
                                                      "token": self.open_form("bank:deposit")})
        self.assert_receipt_redirect(response, "bank:deposit")
        self.assertIn("ConnectionError", logs.output[0])
        self.assertEqual(self.client.get(response["Location"]).status_code, 200)
        self.a.refresh_from_db()
        self.assertEqual(self.a.balance, Decimal("1025.00"))
        self.assertEqual(self.client.get(reverse("bank:live_snapshot")).json()["summary"]["total_balance"], "1,525.00")


@override_settings(CHANNEL_LAYERS=isolated_channel_layers())
class LiveWebSocketDeliveryTests(WebSocketIsolationMixin, LiveDataMixin, TransactionTestCase):
    """Real ASGI app + isolated Redis prefix: dashboard form posts -> one WebSocket event each."""

    HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]

    @classmethod
    def tearDownClass(cls):
        delete_test_prefix_keys()
        super().tearDownClass()

    def setUp(self):
        self.make_accounts()
        self.staff = self.make_staff()
        self.client.force_login(self.staff)

    async def staff_socket(self):
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        socket = self.track(WebsocketCommunicator(asgi_application, "/ws/notifications/",
                                                  headers=self.HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={cookie}".encode())]))
        connected, _ = await socket.connect()
        self.assertTrue(connected)
        self.assertEqual((await socket.receive_json_from())["type"], "connection.established")
        return socket

    async def test_dashboard_operations_arrive_once_and_replays_and_failures_send_nothing(self):
        socket = await self.staff_socket()
        token = await database_sync_to_async(self.open_form)("bank:deposit")
        data = {"account": self.a.pk, "amount": "40.00", "token": token}
        await database_sync_to_async(self.post)("bank:deposit", data)
        event = await socket.receive_json_from(timeout=5)
        self.assertEqual((event["type"], event["amount"], event["account"]), (notifications.DEPOSIT_SUCCESS, "40.00", "****14-A"))
        self.assertEqual(set(event), DEPOSIT_KEYS)

        await database_sync_to_async(self.post)("bank:deposit", data)  # idempotent replay
        failed = {"account": self.b.pk, "amount": "999999.00", "token": await database_sync_to_async(self.open_form)("bank:withdrawal")}
        self.assertEqual((await database_sync_to_async(self.post)("bank:withdrawal", failed)).status_code, 409)
        self.assertTrue(await socket.receive_nothing(timeout=0.8))

        transfer = {"from_account": self.a.pk, "to_account": self.b.pk, "amount": "15.00",
                    "token": await database_sync_to_async(self.open_form)("bank:transfer")}
        await database_sync_to_async(self.post)("bank:transfer", transfer)
        event = await socket.receive_json_from(timeout=5)
        self.assertEqual((event["type"], event["amount"]), (notifications.TRANSFER_SUCCESS, "15.00"))
        self.assertTrue(await socket.receive_nothing(timeout=0.8))  # one event for the two transfer rows

        snapshot = (await database_sync_to_async(self.client.get)(reverse("bank:live_snapshot"))).json()
        self.assertEqual(snapshot["summary"]["transfers"]["count"], 1)
        self.assertEqual(snapshot["recent"][0]["reference"], event["related_reference"])  # newest first: the IN row
        self.assertEqual(snapshot["summary"]["total_balance"], "1,540.00")
        await socket.disconnect()


@skipUnless(find_chrome(), "Google Chrome is not installed; browser harness skipped")
class LiveClientHarnessTests(TestCase):
    """live.js + app.js + banking.js in headless Chrome with a fake WebSocket and fake fetch (virtual time)."""

    def test_live_client(self):
        results, tail = run_browser_harness(LIVE_HARNESS, budget_ms=180000)
        self.assertIsNotNone(results, tail)
        self.assertGreaterEqual(len(results), 22)
        for result in results:
            with self.subTest(result["name"]):
                self.assertTrue(result["ok"], result.get("error"))


LIVE_LAYOUT_HARNESS = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>live layout</title>
<style>iframe{border:0;display:block}</style></head><body>
<pre id="out">PENDING</pre>
%(frames)s
<script>
const events = [
  { event_id: "layout-0001-4000-8000-000000000001", type: "banking.deposit.success", operation: "DEPOSIT", amount: "9999999999.99",
    success: true, reference: "TXN-000000000001", timestamp: "2026-12-20T10:15:30+00:00", account: "****9999" },
  { event_id: "layout-0002-4000-8000-000000000002", type: "banking.withdrawal.success", operation: "WITHDRAWAL", amount: "1234567.89",
    success: true, reference: "TXN-000000000002", timestamp: "2026-12-20T10:15:31+00:00", account: "****0001" },
  { event_id: "layout-0003-4000-8000-000000000003", type: "banking.transfer.success", operation: "TRANSFER", amount: "8888888888.88",
    success: true, reference: "TXN-000000000003", related_reference: "TXN-000000000004", timestamp: "2026-12-20T10:15:32+00:00",
    from_account: "****AAAA", to_account: "****BBBB" },
];
function measure(frame) {
  const doc = frame.contentDocument, win = frame.contentWindow, root = doc.documentElement;
  const live = win.BankLive && win.BankLive.instance;
  if (!live) return { page: frame.dataset.page, width: Number(frame.dataset.width), error: "no live client" };
  win.sessionStorage.clear();
  events.forEach((e) => live.receive(e));
  live.debug.setBellOpen(true, false);
  const vw = root.clientWidth;
  const inside = (el) => { const r = el.getBoundingClientRect(); return r.left >= -1 && r.right <= vw + 1; };
  const offenders = [];
  doc.querySelectorAll("body *").forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.right > vw + 1 && offenders.length < 8) offenders.push(el.tagName + "." + (el.className.baseVal ?? el.className) + "@" + Math.round(r.right));
  });
  const mains = [...doc.querySelectorAll(".notif-main")].map((m) => Math.round(m.getBoundingClientRect().width));
  return {
    page: frame.dataset.page, width: Number(frame.dataset.width), overflow: root.scrollWidth - vw, offenders,
    bell: inside(doc.querySelector("[data-bell-panel]")), toasts: [...doc.querySelectorAll(".toast")].every(inside),
    toastCount: doc.querySelectorAll(".toast").length, feedItems: doc.querySelectorAll(".notif-item").length,
    minFeedText: mains.length ? Math.min(...mains) : null,
  };
}
window.addEventListener("load", () => {
  setTimeout(() => {
    const layout = [...document.querySelectorAll("iframe")].map(measure);
    document.getElementById("out").textContent = "RESULTS:" + JSON.stringify({ layout });
  }, 300);
});
</script></body></html>"""


@skipUnless(find_chrome(), "Google Chrome is not installed; responsive layout check skipped")
@NO_LIVE_DELIVERY
class LiveResponsiveLayoutTests(LiveDataMixin, TestCase):
    """1440 / 820 / 390 / 360 px with live content: open bell, three toasts and a filled feed."""

    SIZES = [1440, 820, 390, 360]

    def test_no_overflow_with_live_content(self):
        self.build()
        self.client.force_login(self.make_staff())
        static_root = (ACCOUNT_DIR / "static").as_uri() + "/"
        pages = {
            "notifications": self.client.get(reverse("bank:notifications")),
            "overview": self.client.get(reverse("bank:overview")),
            "accounts": self.client.get(reverse("bank:accounts")),
            "history": self.client.get(reverse("bank:transactions")),
        }
        with tempfile.TemporaryDirectory(prefix="live-layout-") as folder:
            paths = {}
            for name, response in pages.items():
                self.assertEqual(response.status_code, 200, name)
                # No socket here (app.js removed); live.js stays and is driven by the harness.
                html = re.sub(r'<script src="/static/bank/js/(app|sounds)\.js"[^>]*></script>', "", response.content.decode())
                path = Path(folder) / f"{name}.html"
                path.write_text(html.replace('"/static/', f'"{static_root}'))
                paths[name] = path
            frames = "\n".join(f'<iframe data-page="{n}" data-width="{w}" width="{w}" height="900" src="{p.as_uri()}"></iframe>'
                               for n, p in paths.items() for w in self.SIZES)
            harness = Path(folder) / "harness.html"
            harness.write_text(LIVE_LAYOUT_HARNESS % {"frames": frames})
            results, tail = run_browser_harness(harness)
        self.assertIsNotNone(results, tail)
        self.assertEqual(len(results["layout"]), len(paths) * len(self.SIZES))
        for item in results["layout"]:
            with self.subTest(page=item["page"], width=item["width"]):
                self.assertNotIn("error", item)
                self.assertLessEqual(item["overflow"], 1, item)
                self.assertTrue(item["bell"], item)
                self.assertTrue(item["toasts"], item)
                self.assertEqual(item["toastCount"], 3)
                if item["page"] == "notifications":
                    self.assertEqual(item["feedItems"], 3)
                    self.assertGreaterEqual(item["minFeedText"], 200, item)


# ---------------------------------------------------------------------------
# Step 14F.1: Redis Caching & Performance Lab
#
# The cache runs under this test run's own prefix (bankpractice/test_runner.TEST_CACHE_PREFIX),
# demo data lives in PostgreSQL temporary tables, and banking data is checked after every test.
# ---------------------------------------------------------------------------

import statistics

import redis as redis_py
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache

from . import cache_lab
from bankpractice.test_runner import TEST_CACHE_PREFIX

CACHE_LAB_PY = ACCOUNT_DIR / "cache_lab.py"


def uses_redis_cache():
    return settings.CACHES["default"]["BACKEND"] == "django.core.cache.backends.redis.RedisCache"


def raw_cache_client():
    return redis_py.Redis.from_url(settings.CACHES["default"]["LOCATION"])


class CacheLabDataMixin(BankingPageMixin):
    """Real banking rows in the test database, and a check that the lab never changes them."""

    def setUp(self):
        self.make_accounts()
        services.deposit(self.a.pk, Decimal("10.00"))
        services.transfer(self.a.pk, self.b.pk, Decimal("5.00"))
        # The lab is for active superusers only (the tests below also check ordinary staff are refused).
        self.staff = get_user_model().objects.create_user("cache_admin", password=None, is_staff=True, is_superuser=True)
        self.banking_before = self.banking_snapshot()

    def tearDown(self):
        self.assertEqual(self.banking_snapshot(), self.banking_before, "the cache lab changed banking data")
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'cache_lab%%' "
                           "AND table_schema NOT LIKE 'pg_temp%%'")
            self.assertEqual(cursor.fetchone()[0], 0, "demo tables must be temporary")
        super().tearDown()

    def banking_snapshot(self):
        return (sorted(Account.objects.values_list("account_number", "balance")),
                sorted(Transaction.objects.values_list("pk", "transaction_type", "amount", "balance_after")),
                IdempotencyRecord.objects.count())

    def keys(self, user=None):
        return cache_lab.LabKeys((user or self.staff).pk)


class CacheLabConfigTests(TestCase):
    def test_cache_is_redis_database_1_with_its_own_prefix_and_channel_layer_stays_on_0(self):
        cfg = settings.CACHES["default"]
        if uses_redis_cache():
            self.assertTrue(cfg["LOCATION"].endswith("/1"), cfg["LOCATION"])
            self.assertEqual(cfg["OPTIONS"]["socket_connect_timeout"], settings.CACHE_SOCKET_TIMEOUT)
        self.assertTrue(settings.REDIS_URL.endswith("/0"))
        if uses_redis_layer():
            self.assertEqual(settings.CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]["address"], settings.REDIS_URL)
        self.assertEqual(settings.CACHE_KEY_PREFIX, os.environ.get("CACHE_KEY_PREFIX", "hamro_bank:cache"))
        self.assertEqual(cfg["KEY_PREFIX"], TEST_CACHE_PREFIX)          # tests never use the real prefix
        self.assertTrue(TEST_CACHE_PREFIX.startswith("hamro_bank:test:"))

    def test_same_redis_database_for_cache_and_channels_is_refused(self):
        env = {**os.environ, "CACHE_BACKEND": "redis", "REDIS_URL": "redis://127.0.0.1:6379/0",
               "CACHE_REDIS_URL": "redis://127.0.0.1:6379/0"}
        done = subprocess.run([sys.executable, "manage.py", "check"], cwd=settings.BASE_DIR, env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("CACHE_REDIS_URL must use a different Redis database", done.stderr)

    def test_env_example_documents_the_cache_with_placeholders_only(self):
        example = (settings.BASE_DIR / ".env.example").read_text()
        for line in ("CACHE_BACKEND=redis", "CACHE_REDIS_URL=redis://127.0.0.1:6379/1",
                     "CACHE_KEY_PREFIX=hamro_bank:cache", "CACHE_LAB_TTL=60"):
            self.assertIn(line, example)
        self.assertIn("DB_PASSWORD=<your-database-password>", example)

    def test_lab_never_flushes_redis_and_banking_code_never_uses_the_cache(self):
        import ast
        calls = {node.func.attr.lower() for node in ast.walk(ast.parse(CACHE_LAB_PY.read_text()))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        self.assertFalse(calls & {"clear", "flushdb", "flushall", "keys", "delete_pattern", "execute_command"}, calls)
        self.assertIn("delete", calls)                      # it deletes named keys only
        for module in ("services.py", "consumers.py", "dashboard.py", "operations.py", "forms.py", "chat_consumers.py"):
            self.assertNotIn("django.core.cache import", (ACCOUNT_DIR / module).read_text(), module)


@skipUnless(uses_redis_cache(), "Cache lab tests need CACHE_BACKEND=redis and a running Redis.")
@skipUnless(connection.vendor == "postgresql", "Cache lab tests need PostgreSQL temporary tables.")
class CacheLabLogicTests(CacheLabDataMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.cache = caches["default"]
        self.cache.delete_many(list(self.keys().all()))

    def test_cache_aside_miss_then_hit_with_real_measurements(self):
        first = cache_lab.read_report(self.cache, self.keys())
        second = cache_lab.read_report(self.cache, self.keys())
        self.assertEqual((first["outcome"], second["outcome"]), ("MISS", "HIT"))
        self.assertEqual(first["queries"], 1)                  # the report query
        self.assertEqual(second["queries"], 0)                 # a HIT runs no database query
        self.assertGreater(first["pg_ms"], 0)
        self.assertGreater(second["redis_ms"], 0)
        self.assertIsNone(second["pg_ms"])
        self.assertEqual(first["value"], "25 branches")
        direct = cache_lab.read_report(self.cache, self.keys(), use_cache=False)
        self.assertEqual((direct["outcome"], direct["queries"], direct["redis_ms"]), ("DATABASE", 1, None))

    def test_ttl_expiration(self):
        result = cache_lab.run("expiration", self.staff.pk)
        self.assertTrue(result["passed"], result)
        self.assertEqual([s["outcome"] for s in result["steps"]], ["MISS", "HIT", "MISS"])
        # The normal report is stored with the configured TTL, enforced by Redis itself.
        cache_lab.read_report(self.cache, self.keys())
        ttl = raw_cache_client().ttl(self.cache.make_key(self.keys().report))
        self.assertTrue(0 < ttl <= settings.CACHE_LAB_TTL, ttl)

    def test_stale_data_then_invalidation_after_commit(self):
        result = cache_lab.run("invalidation", self.staff.pk)
        self.assertTrue(result["passed"], result)
        rows = [(s["outcome"], s["value"], s["db_value"], s["stale"]) for s in result["steps"]]
        self.assertEqual(rows, [("MISS", "1000.00", "1000.00", False), ("HIT", "1000.00", "1000.00", False),
                                ("HIT", "1000.00", "1250.00", True), ("MISS", "1500.00", "1500.00", False)])

    def test_rollback_keeps_the_cache_correct_and_shows_the_wrong_way(self):
        result = cache_lab.run("rollback", self.staff.pk)
        self.assertTrue(result["passed"], result)
        rows = [(s["outcome"], s["value"], s["db_value"], s["stale"]) for s in result["steps"]]
        self.assertEqual(rows, [("MISS", "1000.00", "1000.00", False), ("HIT", "1000.00", "1000.00", False),
                                ("HIT", "9999.00", "1000.00", True)])
        self.assertIsNone(self.cache.get(self.keys().balance))    # the phantom value was removed

    def test_simulated_redis_failure_falls_back_to_postgresql(self):
        with self.assertLogs("account.cache_lab", "WARNING") as logs:
            result = cache_lab.run("failure", self.staff.pk)
        self.assertIn("using PostgreSQL", logs.output[0])
        self.assertTrue(result["passed"], result)
        step = result["steps"][0]
        self.assertEqual((step["outcome"], step["value"], step["queries"]), ("FALLBACK", "1000.00", 1))
        self.assertIn("Error", step["error"])
        self.assertLess(step["redis_ms"], 2000)                     # fails fast (short socket timeout)

    def test_real_cache_down_every_action_still_answers_from_postgresql(self):
        broken = RedisCache(cache_lab.UNREACHABLE_REDIS, {"OPTIONS": {"socket_connect_timeout": 0.2, "socket_timeout": 0.2}})
        with mock.patch.object(cache_lab, "lab_cache", return_value=broken), self.assertLogs("account.cache_lab", "WARNING"):
            for action in ("without_cache", "with_cache", "compare", "clear", "invalidation", "rollback"):
                result = cache_lab.run(action, self.staff.pk)
                self.assertNotIn("HIT", [s["outcome"] for s in result["steps"]], action)
            self.assertEqual(cache_lab.run("with_cache", self.staff.pk)["steps"][0]["outcome"], "FALLBACK")
            self.assertIsNone(cache_lab.compare(broken, self.keys()).get("speedup"))  # nothing fabricated
            self.assertFalse(cache_lab.connection_status(broken, self.keys())["ok"])
            self.assertEqual(cache_lab.expiration_status(broken, self.keys())["state"], "unknown")
        broken.close()

    def test_compare_reports_medians_of_real_runs(self):
        result = cache_lab.compare(self.cache, self.keys())
        without = [s for s in result["steps"] if s["outcome"] == "DATABASE"]
        hits = [s for s in result["steps"] if s["outcome"] == "HIT"]
        self.assertEqual((len(without), len(hits)), (cache_lab.COMPARE_RUNS, cache_lab.COMPARE_RUNS))
        self.assertEqual(result["steps"][cache_lab.COMPARE_RUNS]["outcome"], "MISS")  # starts cold
        self.assertEqual(result["pg_ms"], round(statistics.median(s["pg_ms"] for s in without), 3))
        self.assertEqual(result["redis_ms"], round(statistics.median(s["redis_ms"] for s in hits), 3))
        self.assertEqual(result["speedup"], round(result["pg_ms"] / result["redis_ms"], 1))
        self.assertTrue(all(s["queries"] == 1 for s in without) and all(s["queries"] == 0 for s in hits))

    def test_clear_deletes_only_this_users_lab_keys(self):
        other_user = self.make_staff("cache_other")
        client = raw_cache_client()
        unrelated = self.cache.make_key("not-the-lab")
        channel_key = f"{TEST_CHANNEL_PREFIX}:cache-lab-isolation"
        channel_client = redis_py.Redis.from_url(settings.REDIS_URL)
        try:
            self.cache.set("not-the-lab", "keep", 60)
            channel_client.set(channel_key, "keep", ex=60)            # channel-layer database (0)
            cache_lab.read_report(self.cache, self.keys(other_user))
            cache_lab.read_report(self.cache, self.keys())
            cache_lab.connection_status(self.cache, self.keys())
            lab_keys = [k.decode() for k in client.scan_iter(match=f"{TEST_CACHE_PREFIX}:*lab:cache:*")]
            self.assertTrue(lab_keys)
            for key in lab_keys:
                # -1 would mean "never expires". (A key from an earlier test may be about to expire:
                # TTL 0 = under a second left, -2 = already gone. Both are fine.)
                self.assertNotEqual(client.ttl(key), -1, f"{key} must expire")
            result = cache_lab.clear(self.cache, self.keys())
            self.assertIn("Deleted 2 lab key(s)", result["summary"])           # report + ping
            self.assertIsNone(self.cache.get(self.keys().report))
            self.assertIsNotNone(self.cache.get(self.keys(other_user).report))  # another staff member's key
            self.assertEqual(self.cache.get("not-the-lab"), "keep")
            self.assertEqual(channel_client.get(channel_key), b"keep")
            self.assertTrue(client.exists(unrelated))
            self.assertTrue(self.keys().report.startswith(f"lab:cache:u{self.staff.pk}:"))
            self.assertTrue(self.cache.make_key(self.keys().report).startswith(TEST_CACHE_PREFIX + ":"))
        finally:
            channel_client.delete(channel_key)
            channel_client.close()
            client.close()


@skipUnless(uses_redis_cache(), "Cache lab tests need CACHE_BACKEND=redis and a running Redis.")
@skipUnless(connection.vendor == "postgresql", "Cache lab tests need PostgreSQL temporary tables.")
class CacheLabViewTests(CacheLabDataMixin, TransactionTestCase):
    url = "/dashboard/labs/cache/"

    def test_url(self):
        self.assertEqual(reverse("bank:cache_lab"), self.url)

    def test_login_required(self):
        self.assertRedirects(self.client.get(self.url), f"{reverse('bank:login')}?next={self.url}",
                             fetch_redirect_response=False)
        response = self.client.post(self.url, {"action": "with_cache"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("bank:login"), response["Location"])

    def test_non_staff_is_refused_and_nothing_is_cached(self):
        customer = get_user_model().objects.create_user("cache_customer", password=None, is_staff=False)
        self.client.force_login(customer)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "with_cache"}).status_code, 403)
        self.assertIsNone(caches["default"].get(self.keys(customer).report))

    def test_csrf_is_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(self.url, {"action": "with_cache"}).status_code, 403)
        page = client.get(self.url)
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.content.decode()).group(1)
        self.assertEqual(client.post(self.url, {"action": "with_cache", "csrfmiddlewaretoken": token}).status_code, 302)

    def test_bad_action_and_method(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(self.url, {"action": "flushall"}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {}).status_code, 400)
        self.assertEqual(self.client.put(self.url).status_code, 405)

    def test_page_shows_measurements_controls_and_branding(self):
        self.client.force_login(self.staff)
        html = self.client.get(self.url).content.decode()
        for metric in ("status", "hits", "misses", "hit-rate", "pg", "redis", "speedup", "ttl", "expiry"):
            self.assertIn(f'data-cache-metric="{metric}"', html)
        for label in ("Redis cache connection", "Cache HITs", "Cache MISSes", "Cache hit rate", "PostgreSQL query time",
                      "Redis query time", "Speed improvement", "Cache TTL", "Expiration status", "Connected"):
            self.assertIn(label, html)
        for action in cache_lab.ACTIONS:
            self.assertIn(f'name="action" value="{action}"', html)
        self.assertIn("HAMRO BANK", html)
        self.assertIn('class="nav-link is-active" href="/dashboard/labs/"', html)

    def test_hit_miss_counts_reset_and_result_table(self):
        self.client.force_login(self.staff)
        for _ in range(2):
            self.assertRedirects(self.client.post(self.url, {"action": "with_cache"}), self.url + "#lab-result",
                                 fetch_redirect_response=False)
        html = self.client.get(self.url).content.decode()
        self.assertIn("Cache HIT: Redis returned", html)
        stats = self.client.session["cache_lab_stats"]
        self.assertEqual((stats["hits"], stats["misses"]), (1, 1))
        self.assertIn("50.0%", html)
        self.assertRegex(html, r"\d+ s left")
        self.client.post(self.url, {"action": "compare"})
        stats = self.client.session["cache_lab_stats"]
        self.assertIsNotNone(stats["speedup"])
        self.assertIn(f"{stats['speedup']}x", self.client.get(self.url).content.decode())
        self.client.post(self.url, {"action": "reset"})
        self.assertEqual(self.client.session["cache_lab_stats"], cache_lab.empty_stats())
        self.client.post(self.url, {"action": "clear"})
        self.assertIn("Not cached", self.client.get(self.url).content.decode())

    def test_every_action_works_through_the_page(self):
        self.client.force_login(self.staff)
        for action in cache_lab.ACTIONS:
            if action == "failure":                     # the simulated outage logs its fallback
                with self.assertLogs("account.cache_lab", "WARNING"):
                    self.assertEqual(self.client.post(self.url, {"action": action}).status_code, 302, action)
            else:
                self.assertEqual(self.client.post(self.url, {"action": action}).status_code, 302, action)
            result = self.client.session["cache_lab_result"]
            self.assertEqual(result["action"], action)
            self.assertIsNot(result.get("passed"), False, result)
            self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_page_works_when_redis_is_down(self):
        self.client.force_login(self.staff)
        broken = RedisCache(cache_lab.UNREACHABLE_REDIS, {"OPTIONS": {"socket_connect_timeout": 0.2, "socket_timeout": 0.2}})
        with mock.patch.object(cache_lab, "lab_cache", return_value=broken), self.assertLogs("account.cache_lab", "WARNING"):
            self.client.post(self.url, {"action": "with_cache"})
            html = self.client.get(self.url).content.decode()
        broken.close()
        self.assertIn("Unavailable", html)
        self.assertIn("FALLBACK", html)
        self.assertIn("1 fallback", html)

    def test_labs_page_links_to_the_lab_and_dashboard_does_not_use_the_cache(self):
        self.client.force_login(self.staff)
        labs = self.client.get(reverse("bank:labs"))
        self.assertContains(labs, f'href="{self.url}"')
        self.assertContains(labs, "Planned for Step 14F")
        boom = mock.Mock(side_effect=AssertionError("the banking dashboard must not use the cache"))
        with mock.patch.object(RedisCache, "get", boom), mock.patch.object(RedisCache, "set", boom):
            for name in ("bank:overview", "bank:accounts", "bank:transactions", "bank:notifications", "bank:live_snapshot"):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
            self.assertEqual(self.client.get(reverse("bank:deposit")).status_code, 200)
            self.assert_receipt_redirect(self.post("bank:deposit", {"account": self.a.pk, "amount": "1.00",
                                                                    "token": self.open_form("bank:deposit")}), "bank:deposit")
        boom.assert_not_called()
        self.banking_before = self.banking_snapshot()   # this test made one real deposit on purpose (test database)


@skipUnless(find_chrome(), "Google Chrome is not installed; browser harness skipped")
@skipUnless(uses_redis_cache(), "Cache lab tests need CACHE_BACKEND=redis and a running Redis.")
class CacheLabLayoutTests(CacheLabDataMixin, TransactionTestCase):
    SIZES = [1440, 820, 390, 360]

    def test_no_horizontal_overflow(self):
        self.client.force_login(self.staff)
        static_root = (ACCOUNT_DIR / "static").as_uri() + "/"
        url = reverse("bank:cache_lab")
        pages = {"empty": self.client.get(url)}
        self.client.post(url, {"action": "compare"})
        pages["compare"] = self.client.get(url)
        with self.assertLogs("account.cache_lab", "WARNING"):      # the simulated outage logs its fallback
            self.client.post(url, {"action": "failure"})
        pages["failure"] = self.client.get(url)
        with tempfile.TemporaryDirectory(prefix="cache-layout-") as folder:
            paths = {}
            for name, response in pages.items():
                self.assertEqual(response.status_code, 200, name)
                html = re.sub(r'<script src="/static/bank/js/(app|sounds)\.js"[^>]*></script>', "", response.content.decode())
                path = Path(folder) / f"{name}.html"
                path.write_text(html.replace('"/static/', f'"{static_root}'))
                paths[name] = path
            frames = "\n".join(f'<iframe data-page="{n}" data-width="{w}" width="{w}" height="900" src="{p.as_uri()}"></iframe>'
                               for n, p in paths.items() for w in self.SIZES)
            harness = Path(folder) / "harness.html"
            harness.write_text(LAYOUT_HARNESS % {"frames": frames, "sizes": json.dumps(self.SIZES)})
            results, tail = run_browser_harness(harness)
        self.assertIsNotNone(results, tail)
        self.assertEqual(len(results["layout"]), len(paths) * len(self.SIZES))
        for item in results["layout"]:
            self.assertLessEqual(item["overflow"], 1, item)


@skipUnless(uses_redis_cache(), "Cache lab tests need CACHE_BACKEND=redis and a running Redis.")
@skipUnless(connection.vendor == "postgresql", "Cache lab tests need PostgreSQL temporary tables.")
class CacheLabAuthorizationTests(CacheLabDataMixin, TransactionTestCase):
    """Only ACTIVE SUPERUSERS may see, open or use the Redis Caching Lab; ordinary staff are refused everywhere."""

    url = "/dashboard/labs/cache/"

    def setUp(self):
        super().setUp()
        self.ordinary = self.make_staff("cache_ordinary_staff")

    def lab_keys_in_redis(self, user):
        client = raw_cache_client()
        try:
            return [k for k in client.scan_iter(match=f"{TEST_CACHE_PREFIX}:*lab:cache:u{user.pk}:*")]
        finally:
            client.close()

    def test_ordinary_staff_get_403_for_the_page_and_every_action(self):
        self.client.force_login(self.ordinary)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Superuser access only", status_code=403)
        self.assertNotContains(response, "Cache HITs", status_code=403)
        for action in cache_lab.ACTIONS + ("not-an-action",):
            self.assertEqual(self.client.post(self.url, {"action": action}).status_code, 403, action)
        for method in ("head", "put", "delete", "patch"):
            self.assertEqual(getattr(self.client, method)(self.url).status_code, 403, method)
        self.assertNotIn("cache_lab_stats", self.client.session)
        self.assertNotIn("cache_lab_result", self.client.session)
        self.assertEqual(self.lab_keys_in_redis(self.ordinary), [])       # nothing ran, nothing was cached

    def test_ordinary_staff_with_a_valid_csrf_token_are_still_refused(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.ordinary)
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', client.get(reverse("bank:labs")).content.decode()).group(1)
        self.assertEqual(client.post(self.url, {"action": "compare", "csrfmiddlewaretoken": token}).status_code, 403)
        self.assertEqual(self.lab_keys_in_redis(self.ordinary), [])

    def test_link_is_hidden_from_ordinary_staff_and_shown_to_superusers(self):
        self.client.force_login(self.ordinary)
        labs = self.client.get(reverse("bank:labs"))
        self.assertEqual(labs.status_code, 200)                           # the Practical Labs page itself stays open
        self.assertNotContains(labs, self.url)
        self.assertNotContains(labs, "Redis Caching")
        self.assertContains(labs, "Planned for Step 14F")
        for name in ("bank:overview", "bank:accounts", "bank:profile"):
            self.assertNotContains(self.client.get(reverse(name)), self.url)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse("bank:labs")), f'href="{self.url}"')

    def test_active_superuser_can_open_and_use_the_lab(self):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self.url), "Cache HITs")
        self.assertEqual(self.client.post(self.url, {"action": "with_cache"}).status_code, 302)
        self.assertEqual(self.client.session["cache_lab_result"]["action"], "with_cache")

    def test_losing_superuser_status_takes_effect_on_the_next_request(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        get_user_model().objects.filter(pk=self.staff.pk).update(is_superuser=False)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "with_cache"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("bank:labs")), self.url)

    def test_inactive_or_non_staff_superusers_are_refused(self):
        inactive = get_user_model().objects.create_user("cache_inactive_admin", password=None, is_staff=True,
                                                       is_superuser=True, is_active=False)
        self.client.force_login(inactive)
        for response in (self.client.get(self.url), self.client.post(self.url, {"action": "with_cache"})):
            self.assertIn(response.status_code, (302, 403))               # never the lab
            self.assertNotContains(response, "Cache HITs", status_code=response.status_code)
        not_staff = get_user_model().objects.create_user("cache_superuser_not_staff", password=None,
                                                        is_staff=False, is_superuser=True)
        self.client.force_login(not_staff)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "with_cache"}).status_code, 403)
        self.assertEqual(self.lab_keys_in_redis(inactive) + self.lab_keys_in_redis(not_staff), [])

    def test_other_staff_pages_keep_their_original_403_wording(self):
        customer = get_user_model().objects.create_user("cache_customer2", password=None, is_staff=False)
        self.client.force_login(customer)
        response = self.client.get(reverse("bank:overview"))
        self.assertContains(response, "Staff access only", status_code=403)
        self.assertContains(response, "limited to active staff accounts", status_code=403)


# ---------------------------------------------------------------------------
# Step 14F.2: Celery Background Tasks & Scheduling Lab
# Celery runs under this test run's own key prefix, lab prefix, queue and artifact folder
# (bankpractice/test_runner.py). Integration tests start REAL worker and Beat processes that consume
# only test queues and connect to the test database; banking data is checked after every test.
# ---------------------------------------------------------------------------

import signal
import uuid
import time as _time

from bankpractice.celery import app as celery_app
from bankpractice.test_runner import (TEST_CELERY_BASE, TEST_CELERY_KEY_PREFIX, TEST_CELERY_LAB_PREFIX,
                                      TEST_CELERY_QUEUE)

from . import celery_lab
from . import tasks as lab_tasks

CELERY_LAB_PY = ACCOUNT_DIR / "celery_lab.py"
TASKS_PY = ACCOUNT_DIR / "tasks.py"
CELERY_URL = "/dashboard/labs/celery/"
CELERY_STATUS_URL = "/dashboard/labs/celery/status/"


def celery_redis(url):
    return redis_py.Redis.from_url(url, decode_responses=True)


def celery_redis_up():
    try:
        for url in (settings.CELERY_BROKER_URL, settings.CELERY_RESULT_BACKEND):
            client = celery_redis(url)
            client.ping()
            client.close()
        return True
    except redis_py.RedisError:
        return False


CELERY_SKIP = "Celery lab tests need a running Redis and PostgreSQL."


def pdf_xref_is_valid(data):
    """Every xref offset of a PDF must point at the start of 'N 0 obj'."""
    start = int(re.search(rb"startxref\n(\d+)\n%%EOF\n$", data).group(1))
    table = data[start:].split(b"trailer")[0].split(b"\n")
    count = int(table[1].split()[1])
    offsets = [int(line[:10]) for line in table[3:3 + count - 1]]
    return all(data[offset:].startswith(b"%d 0 obj" % number) for number, offset in enumerate(offsets, 1))


class CeleryProcess:
    """A real `celery worker` or `celery beat` subprocess using only this test run's isolated resources."""

    def __init__(self, kind, queue, name=None, beat_seconds=None):
        self.kind, self.queue, self.name, self.beat_seconds = kind, queue, name, beat_seconds
        self.folder = tempfile.mkdtemp(prefix=f"hamro-celery-{kind}-")
        self.log_path = Path(self.folder) / f"{kind}.log"
        self.process = None

    def env(self):
        env = {**os.environ,
               "DB_NAME": connection.settings_dict["NAME"],          # the TEST database
               "CELERY_KEY_PREFIX": settings.CELERY_KEY_PREFIX, "CELERY_LAB_PREFIX": settings.CELERY_LAB_PREFIX,
               "CELERY_LAB_QUEUE": self.queue, "CELERY_TASK_DEFAULT_QUEUE": self.queue,
               "CELERY_LAB_ARTIFACT_DIR": str(settings.CELERY_LAB_ARTIFACT_DIR),
               "CHANNELS_REDIS_PREFIX": TEST_CHANNEL_PREFIX, "CACHE_KEY_PREFIX": TEST_CACHE_PREFIX,
               "CELERY_BEAT_SCHEDULE_FILENAME": str(Path(self.folder) / "celerybeat-schedule")}
        if self.beat_seconds:
            env["CELERY_LAB_BEAT_SECONDS"] = str(self.beat_seconds)
        return env

    def start(self, ready_text, timeout=60):
        if self.kind == "worker":
            args = ["worker", "-Q", self.queue, "-n", f"{self.name}@%h", "--concurrency=2", "--loglevel=info",
                    "--without-gossip", "--without-mingle"]
        else:
            args = ["beat", "--loglevel=info"]
        self.log = open(self.log_path, "w")
        self.process = subprocess.Popen([sys.executable, "-m", "celery", "-A", "bankpractice", *args],
                                        cwd=settings.BASE_DIR, env=self.env(), stdout=self.log,
                                        stderr=subprocess.STDOUT, start_new_session=True)
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            if ready_text in self.log_path.read_text():
                return
            if self.process.poll() is not None:
                break
            _time.sleep(0.2)
        tail = self.tail()
        self.stop()
        raise AssertionError(f"celery {self.kind} did not start:\n{tail}")

    def tail(self, lines=30):
        try:
            return "\n".join(self.log_path.read_text().splitlines()[-lines:])
        except OSError:
            return ""

    def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)          # warm shutdown
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=10)
        try:
            os.killpg(self.process.pid, 0)                    # pool children left behind?
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.log.close()
        self.process = None
        shutil.rmtree(self.folder, ignore_errors=True)


class CeleryLabDataMixin(BankingPageMixin):
    """Real banking rows in the test database, and a check that the Celery lab never changes them."""

    def setUp(self):
        self.make_accounts()
        services.deposit(self.a.pk, Decimal("10.00"))
        services.transfer(self.a.pk, self.b.pk, Decimal("5.00"))
        self.staff = get_user_model().objects.create_user("celery_admin", password=None, is_staff=True, is_superuser=True)
        self.banking_before = self.banking_snapshot()

    def tearDown(self):
        self.assertEqual(self.banking_snapshot(), self.banking_before, "the Celery lab changed banking data")
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'celery_lab%%' "
                           "AND table_schema NOT LIKE 'pg_temp%%'")
            self.assertEqual(cursor.fetchone()[0], 0, "demo tables must be temporary")
        celery_lab.clear(self.staff.pk)
        super().tearDown()

    def banking_snapshot(self):
        return (sorted(Account.objects.values_list("account_number", "balance")),
                sorted(Transaction.objects.values_list("pk", "transaction_type", "amount", "balance_after")),
                IdempotencyRecord.objects.count(), ChatMessage.objects.count())

    def rows(self, user=None):
        return {row["id"]: row for row in celery_lab.task_rows((user or self.staff).pk, limit=100)}

    def wait_for(self, task_id, states=("SUCCESS", "FAILURE"), timeout=30, user=None):
        deadline = _time.monotonic() + timeout
        seen = []
        while _time.monotonic() < deadline:
            row = self.rows(user).get(task_id)
            if row and (not seen or seen[-1] != row["state"]):
                seen.append(row["state"])
            # Final only when the worker's own record is final too (task_postrun runs after Celery stores the result).
            if row and row["state"] in states and row["backend_state"] is None and row["total_ms"] is not None:
                return row, seen
            _time.sleep(0.1)
        self.fail(f"task {task_id[:8]} did not reach {states} in {timeout} s (states seen: {seen}); "
                  f"worker log:\n{getattr(self, 'worker_tail', lambda: '')()}")


@skipUnless(celery_redis_up(), CELERY_SKIP)
class CeleryLabConfigTests(TestCase):
    def test_broker_and_results_use_redis_databases_2_and_3_apart_from_channels_and_cache(self):
        self.assertTrue(settings.CELERY_BROKER_URL.endswith("/2"), settings.CELERY_BROKER_URL)
        self.assertTrue(settings.CELERY_RESULT_BACKEND.endswith("/3"), settings.CELERY_RESULT_BACKEND)
        self.assertTrue(settings.REDIS_URL.endswith("/0"))
        self.assertTrue(settings.CACHE_REDIS_URL.endswith("/1"))
        self.assertEqual(celery_app.conf.broker_url, settings.CELERY_BROKER_URL)
        self.assertEqual(celery_app.conf.result_backend, settings.CELERY_RESULT_BACKEND)

    def test_tests_use_their_own_prefixes_queue_and_artifact_folder(self):
        self.assertTrue(TEST_CELERY_BASE.startswith("hamro_bank:test:"))
        self.assertEqual(settings.CELERY_KEY_PREFIX, TEST_CELERY_KEY_PREFIX)
        self.assertEqual(settings.CELERY_LAB_PREFIX, TEST_CELERY_LAB_PREFIX)
        self.assertEqual(settings.CELERY_LAB_QUEUE, TEST_CELERY_QUEUE)
        self.assertEqual(celery_app.conf.broker_transport_options["global_keyprefix"], TEST_CELERY_KEY_PREFIX)
        self.assertEqual(celery_app.conf.result_backend_transport_options["global_keyprefix"], TEST_CELERY_KEY_PREFIX)
        self.assertEqual(celery_app.conf.task_default_queue, TEST_CELERY_QUEUE)
        self.assertTrue(celery_app.backend.get_key_for_task("x").startswith(TEST_CELERY_KEY_PREFIX.encode()))
        self.assertNotIn(str(settings.BASE_DIR), str(settings.CELERY_LAB_ARTIFACT_DIR))
        # the real values the dev server uses
        self.assertEqual(os.environ.get("CELERY_KEY_PREFIX", "hamro_bank:celery:"), "hamro_bank:celery:")

    def test_safe_serialization_time_limits_and_result_expiry(self):
        conf = celery_app.conf
        self.assertEqual(conf.task_serializer, "json")
        self.assertEqual(conf.result_serializer, "json")
        self.assertEqual(list(conf.accept_content), ["json"])
        self.assertEqual(list(conf.result_accept_content), ["json"])
        self.assertEqual(conf.result_expires.total_seconds() if hasattr(conf.result_expires, "total_seconds")
                         else conf.result_expires, settings.CELERY_RESULT_EXPIRES)
        self.assertGreater(conf.task_time_limit, conf.task_soft_time_limit)
        self.assertLessEqual(conf.task_time_limit, 120)
        self.assertTrue(conf.task_track_started)
        self.assertEqual(conf.worker_prefetch_multiplier, 1)
        self.assertLessEqual(conf.broker_connection_timeout, 2)
        self.assertEqual(conf.beat_schedule["celery-lab-scheduled-tick"]["task"], lab_tasks.lab_scheduled_tick.name)

    def test_settings_refuse_shared_redis_databases(self):
        cases = [({"CELERY_BROKER_URL": "redis://127.0.0.1:6379/1"}, "CELERY_BROKER_URL must use a different Redis database from CACHE_REDIS_URL"),
                 ({"CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/0"}, "CELERY_RESULT_BACKEND must use a different Redis database from REDIS_URL"),
                 ({"CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/2"}, "must use different Redis databases")]
        for extra, message in cases:
            env = {**os.environ, "CACHE_BACKEND": "redis", "REDIS_URL": "redis://127.0.0.1:6379/0",
                   "CACHE_REDIS_URL": "redis://127.0.0.1:6379/1", **extra}
            done = subprocess.run([sys.executable, "manage.py", "check"], cwd=settings.BASE_DIR, env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertNotEqual(done.returncode, 0, extra)
            self.assertIn(message, done.stderr, extra)

    def test_env_example_requirements_and_gitignore(self):
        example = (settings.BASE_DIR / ".env.example").read_text()
        for line in ("CELERY_BROKER_URL=redis://127.0.0.1:6379/2", "CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/3",
                     "CELERY_KEY_PREFIX=hamro_bank:celery:", "CELERY_TASK_DEFAULT_QUEUE=hamro_bank"):
            self.assertIn(line, example)
        self.assertIn("celery==5.7.0", (settings.BASE_DIR / "requirements.txt").read_text().splitlines())
        ignored = (settings.BASE_DIR / ".gitignore").read_text()
        self.assertIn("var/", ignored)
        self.assertIn("celerybeat-schedule", ignored)

    def test_banking_code_never_uses_celery_and_lab_never_flushes_or_touches_banking_models(self):
        import ast
        for module in ("services.py", "consumers.py", "dashboard.py", "operations.py", "forms.py", "models.py",
                       "chat_consumers.py", "notifications.py"):
            source = (ACCOUNT_DIR / module).read_text()
            for word in ("celery", "tasks", ".delay(", "apply_async"):
                self.assertNotIn(word, source, f"{module} mentions {word}")
        for path in (CELERY_LAB_PY, TASKS_PY):
            tree = ast.parse(path.read_text())
            calls = {node.func.attr.lower() for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
            self.assertFalse(calls & {"flushdb", "flushall", "keys", "execute_command"}, (path.name, calls))
            imported = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                        for alias in node.names}
            imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
            for forbidden in ("models", "services", "Account", "Transaction", "IdempotencyRecord", "send_mail",
                              "django.core.mail", "pickle"):
                self.assertNotIn(forbidden, imported, (path.name, forbidden))


@skipUnless(celery_redis_up(), CELERY_SKIP)
@skipUnless(connection.vendor == "postgresql", CELERY_SKIP)
@override_settings(CELERY_LAB_QUEUE=f"{TEST_CELERY_QUEUE}.noworker", CELERY_LAB_SLOW_SECONDS=0.3)
class CeleryLabLogicTests(CeleryLabDataMixin, TransactionTestCase):
    """Lab behaviour that needs no worker: tasks are really published, but no worker consumes this queue."""

    def queue_length(self, queue=None):
        client = celery_redis(settings.CELERY_BROKER_URL)
        try:
            return client.llen(celery_lab.broker_queue_keys(queue or celery_lab.lab_queue())[0])
        finally:
            client.close()

    def test_dispatch_records_the_task_then_publishes_it_to_the_test_queue(self):
        before = self.queue_length()
        sent = celery_lab.dispatch(lab_tasks.lab_slow_job, self.staff.pk, "async", "Slow job", args=[0.1])
        self.assertEqual(sent["state"], "PENDING")
        self.assertIsNone(sent["error"])
        self.assertIsNotNone(sent["dispatch_ms"])
        self.assertEqual(self.queue_length(), before + 1)
        row = self.rows()[sent["task_id"]]
        self.assertEqual((row["state"], row["demo"], row["task"]), ("PENDING", "async", "lab_slow_job"))
        message = json.loads(celery_redis(settings.CELERY_BROKER_URL).lindex(
            celery_lab.broker_queue_keys(celery_lab.lab_queue())[0], 0))
        self.assertEqual(message["content-type"], "application/json")      # JSON, never pickle
        self.assertEqual(message["headers"]["id"], sent["task_id"])

    def test_dispatch_reports_a_broker_error_instead_of_raising(self):
        from kombu.exceptions import OperationalError
        with mock.patch.object(lab_tasks.lab_slow_job, "apply_async", side_effect=OperationalError("refused")):
            sent = celery_lab.dispatch(lab_tasks.lab_slow_job, self.staff.pk, "async", "Slow job", args=[0.1])
        self.assertEqual((sent["state"], sent["error"]), ("NOT_QUEUED", "OperationalError"))
        self.assertEqual(self.rows()[sent["task_id"]]["state"], "NOT_QUEUED")

    def test_worker_signal_updates_only_touch_lab_records(self):
        self.assertFalse(celery_lab.mark_started("not-a-lab-task"))
        self.assertFalse(celery_lab.mark_finished("not-a-lab-task", "SUCCESS", {}))
        task_id = str(uuid.uuid4())
        celery_lab.create_record(self.staff.pk, task_id, "retry", "Gateway", lab_tasks.lab_unreliable_gateway.name)
        celery_lab.mark_started(task_id, "w1@test")
        from celery.exceptions import Retry
        celery_lab.mark_finished(task_id, "RETRY", Retry(exc=lab_tasks.TransientGatewayError("timeout"), when=1))
        self.assertEqual(self.rows()[task_id]["state"], "RETRY")
        celery_lab.mark_started(task_id, "w1@test")
        celery_lab.mark_finished(task_id, "SUCCESS", {"attempts": 2})
        row = self.rows()[task_id]
        self.assertEqual((row["state"], row["retries"], row["countdowns"], row["attempts"]), ("SUCCESS", 1, [1], 2))
        self.assertEqual(row["result"], "attempts: 2")
        self.assertIn("TransientGatewayError", row["retry_reason"])
        self.assertIsNone(row["error"])
        self.assertIsNotNone(row["runtime_ms"])
        self.assertIsNotNone(row["total_ms"])

    def test_result_is_read_from_celery_while_the_worker_signal_has_not_run_yet(self):
        task_id = str(uuid.uuid4())
        celery_lab.create_record(self.staff.pk, task_id, "async", "Gap", lab_tasks.lab_slow_job.name)
        celery_app.backend.store_result(task_id, {"job": "x", "seconds": 1.0}, "SUCCESS")   # as the worker does first
        row = self.rows()[task_id]
        self.assertEqual((row["state"], row["backend_state"], row["result"]), ("SUCCESS", "SUCCESS", "job: x · seconds: 1.0"))
        self.assertIsNone(row["runtime_ms"])                                # not invented: the signal measures it
        failed = str(uuid.uuid4())
        celery_lab.create_record(self.staff.pk, failed, "states", "Gap failure", lab_tasks.lab_always_fails.name)
        celery_app.backend.store_result(failed, lab_tasks.SimulatedTaskError("boom"), "FAILURE")
        self.assertEqual(self.rows()[failed]["error"], "SimulatedTaskError: boom")

    def test_counts_come_only_from_recorded_states(self):
        rows = [{"state": s, "retries": r} for s, r in
                (("PENDING", 0), ("STARTED", 0), ("SUCCESS", 2), ("FAILURE", 0), ("RETRY", 1), ("NOT_QUEUED", 0), ("REVOKED", 0))]
        counts = celery_lab.count_states(rows)
        self.assertEqual(counts, {"pending": 1, "running": 1, "succeeded": 1, "failed": 1, "retry_waiting": 1,
                                  "retries": 3, "retried_tasks": 2, "revoked": 1, "not_queued": 1, "total": 7})
        self.assertEqual(celery_lab.count_states([])["total"], 0)

    def test_no_worker_is_reported_when_none_answers(self):
        status = celery_lab.worker_status(timeout=0.3)
        self.assertEqual((status["online"], status["names"]), (0, []))      # never invented

    def test_receipt_pdf_is_a_valid_minimal_pdf_with_synthetic_data_only(self):
        task_id = str(uuid.uuid4())
        info = celery_lab.write_receipt(self.staff.pk, task_id, "LAB-001234", "w1@test")
        data = celery_lab.receipt_path(self.staff.pk, task_id).read_bytes()
        self.assertEqual(info["bytes"], len(data))
        self.assertTrue(data.startswith(b"%PDF-1.4\n"))
        self.assertTrue(data.endswith(b"%%EOF\n"))
        self.assertTrue(pdf_xref_is_valid(data))
        for text in (b"HAMRO BANK", b"Smart Banking Solutions", b"DEMO RECEIPT - SYNTHETIC DATA", b"LAB-001234"):
            self.assertIn(text, data)
        for account in Account.objects.all():
            self.assertNotIn(account.account_number.encode(), data)
        self.assertNotIn(str(settings.CELERY_LAB_ARTIFACT_DIR), str(settings.BASE_DIR / "account" / "static"))

    def test_receipt_path_rejects_anything_but_a_task_id(self):
        for bad in ("../../etc/passwd", "x", "", "0" * 36, str(uuid.uuid4()).upper(), str(uuid.uuid4()) + "/x"):
            with self.assertRaises(ValueError, msg=bad):
                celery_lab.receipt_path(self.staff.pk, bad)

    def test_notice_side_effect_happens_once_per_job(self):
        first = celery_lab.apply_notice_once(self.staff.pk, "job-1", "t1")
        second = celery_lab.apply_notice_once(self.staff.pk, "job-1", "t2")
        other = celery_lab.apply_notice_once(self.staff.pk, "job-2", "t3")
        self.assertEqual((first["applied"], first["effect_count"]), (True, 1))
        self.assertEqual((second["applied"], second["effect_count"]), (False, 1))
        self.assertEqual((other["applied"], other["effect_count"]), (True, 1))

    def test_duplicate_requests_send_one_task(self):
        before = self.queue_length()
        result = celery_lab.run("duplicate", self.staff.pk)
        self.assertEqual([s["state"] for s in result["steps"]], ["PENDING", "SKIPPED", "SKIPPED", "PENDING"])
        self.assertEqual(self.queue_length(), before + 2)                   # 1 job + 1 simulated redelivery
        first = result["steps"][0]["task_id"]
        guards = list(celery_lab.store().scan_iter(match=celery_lab.user_prefix(self.staff.pk) + "dedupe:*"))
        self.assertEqual(len(guards), 1)
        job_key = guards[0].rsplit("dedupe:", 1)[1]
        self.assertEqual(first, str(uuid.uuid5(celery_lab.DEDUPE_NAMESPACE, f"u{self.staff.pk}:{job_key}")))  # deterministic
        self.assertEqual(celery_lab.store().get(guards[0]), first)
        self.assertGreater(celery_lab.store().ttl(guards[0]), 0)
        self.assertIn(first[:8], result["steps"][1]["note"])

    def test_rollback_never_sends_the_on_commit_task(self):
        result = celery_lab.run("rollback", self.staff.pk)
        self.assertEqual(result["steps"][0]["state"], "NOT SENT")
        rollback_tasks = [r for r in self.rows().values() if r["demo"] == "rollback"]
        self.assertEqual(len(rollback_tasks), 1)                            # only the wrong-way task exists
        self.assertIn("rolled back", rollback_tasks[0]["label"])

    def test_on_commit_task_is_sent_only_after_commit(self):
        before = self.queue_length()
        result = celery_lab.run("on_commit", self.staff.pk)
        self.assertEqual(result["steps"][0]["state"], "NOT SENT YET")       # nothing sent while the transaction was open
        self.assertEqual(result["steps"][1]["state"], "PENDING")
        self.assertEqual(self.queue_length(), before + 2)
        self.assertGreaterEqual(result["request_ms"], 2 * celery_lab.TXN_HOLD_SECONDS * 1000)

    def test_broker_failure_keeps_the_committed_change_and_reports_the_lost_task(self):
        result = celery_lab.run("broker_down", self.staff.pk)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["steps"][0]["state"], "COMMITTED")
        self.assertEqual((result["steps"][1]["state"], result["steps"][1]["error"]), ("NOT_QUEUED", "OperationalError"))
        self.assertLess(result["steps"][1]["dispatch_ms"], 3000)
        self.assertIn("outbox", result["summary"])
        self.assertEqual(celery_redis(settings.CELERY_BROKER_URL).ping(), True)   # the real Redis kept running

    def test_worker_unavailable_leaves_the_task_pending_in_its_own_queue(self):
        result = celery_lab.run("worker_down", self.staff.pk)
        step = result["steps"][0]
        self.assertEqual(step["state"], "PENDING")
        self.assertEqual(self.queue_length(celery_lab.offline_queue(self.staff.pk)), 1)
        self.assertEqual(self.rows()[step["task_id"]]["state"], "PENDING")
        celery_lab.clear(self.staff.pk)
        self.assertEqual(self.queue_length(celery_lab.offline_queue(self.staff.pk)), 0)

    def test_scheduler_status_and_switch(self):
        self.assertFalse(celery_lab.scheduler_status(self.staff.pk)["running"])
        other = get_user_model().objects.create_user("celery_admin_2", password=None, is_staff=True, is_superuser=True)
        try:
            celery_lab.run("beat_start", self.staff.pk)
            status = celery_lab.scheduler_status(self.staff.pk)
            self.assertEqual(status["enabled_for"], "you")
            self.assertLessEqual(status["enabled_ttl"], celery_lab.BEAT_SWITCH_SECONDS)
            self.assertEqual(celery_lab.scheduler_status(other.pk)["enabled_for"], "another superuser")
            self.assertFalse(celery_lab.run("beat_start", other.pk)["passed"] is None)
            celery_lab.run("beat_stop", other.pk)                           # cannot switch off someone else's
            self.assertEqual(celery_lab.scheduler_status(self.staff.pk)["enabled_for"], "you")
            self.assertEqual(lab_tasks.lab_scheduled_tick.apply(task_id=str(uuid.uuid4())).get()["recorded"], True)
            celery_lab.store().set(celery_lab.beat_key("last_sent"), repr(_time.time()))
            self.assertTrue(celery_lab.scheduler_status(self.staff.pk)["running"])
            self.assertEqual(celery_lab.scheduler_status(self.staff.pk)["ticks"], 1)
            celery_lab.run("beat_stop", self.staff.pk)
            self.assertIsNone(celery_lab.scheduler_status(self.staff.pk)["enabled_for"])
            self.assertEqual(lab_tasks.lab_scheduled_tick.apply(task_id=str(uuid.uuid4())).get()["recorded"], False)
        finally:
            celery_lab.store().delete(celery_lab.beat_key("enabled"), celery_lab.beat_key("last_sent"),
                                      celery_lab.beat_key("last_run"))
            celery_lab.clear(other.pk)

    def test_clear_removes_only_this_users_lab_data(self):
        other = get_user_model().objects.create_user("celery_admin_3", password=None, is_staff=True, is_superuser=True)
        mine = celery_lab.dispatch(lab_tasks.lab_slow_job, self.staff.pk, "async", "Mine", args=[0.1])["task_id"]
        theirs = celery_lab.dispatch(lab_tasks.lab_slow_job, other.pk, "async", "Theirs", args=[0.1])["task_id"]
        celery_lab.write_receipt(self.staff.pk, mine, "LAB-000001", None)
        celery_lab.write_receipt(other.pk, theirs, "LAB-000002", None)
        celery_lab.apply_notice_once(self.staff.pk, "job", mine)
        celery_lab.apply_notice_once(other.pk, "job", theirs)
        try:
            result = celery_lab.clear(self.staff.pk)
            self.assertEqual(result["deleted"]["records"], 1)
            self.assertEqual(result["deleted"]["files"], 1)
            self.assertEqual(self.rows(), {})
            self.assertFalse(celery_lab.receipt_path(self.staff.pk, mine).exists())
            self.assertEqual(list(self.rows(other)), [theirs])
            self.assertTrue(celery_lab.receipt_path(other.pk, theirs).exists())
            self.assertEqual(celery_lab.apply_notice_once(other.pk, "job", "again")["applied"], False)
            self.assertEqual(celery_lab.apply_notice_once(self.staff.pk, "job", "again")["applied"], True)
        finally:
            celery_lab.clear(other.pk)


@skipUnless(celery_redis_up(), CELERY_SKIP)
@skipUnless(connection.vendor == "postgresql", CELERY_SKIP)
@override_settings(CELERY_LAB_QUEUE=f"{TEST_CELERY_QUEUE}.worker", CELERY_LAB_SLOW_SECONDS=1.0)
class CeleryLabWorkerIntegrationTests(CeleryLabDataMixin, TransactionTestCase):
    """A REAL Celery worker process (not eager mode) runs the lab tasks against the test database."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.worker = CeleryProcess("worker", f"{TEST_CELERY_QUEUE}.worker", name=f"labtest-{TEST_CELERY_BASE[-12:]}")
        try:
            cls.worker.start("ready.")
        except Exception:
            super().tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()
        super().tearDownClass()

    def worker_tail(self):
        return self.worker.tail()

    def test_worker_broker_and_result_backend_status_are_measured(self):
        status = celery_lab.worker_status()
        self.assertEqual(status["online"], 1, status)
        self.assertTrue(status["names"][0].startswith(self.worker.name + "@"), status)
        self.assertTrue(celery_lab.broker_status()["ok"])
        self.assertTrue(celery_lab.results_status()["ok"])

    def test_async_returns_sooner_than_sync_but_the_work_takes_as_long(self):
        sync = celery_lab.run("sync", self.staff.pk)
        self.assertGreaterEqual(sync["request_ms"], 1000)
        sent = celery_lab.run("async", self.staff.pk)
        self.assertLess(sent["request_ms"], 500)
        self.assertLess(sent["async_request_ms"], sync["sync_request_ms"])
        row, seen = self.wait_for(sent["async_task_id"])
        self.assertEqual(row["state"], "SUCCESS")
        self.assertGreaterEqual(row["runtime_ms"], 1000)
        self.assertGreaterEqual(row["total_ms"], row["runtime_ms"])
        self.assertTrue(row["worker"].startswith(self.worker.name))
        self.assertEqual(celery_app.AsyncResult(sent["async_task_id"]).state, "SUCCESS")   # Celery's own backend agrees

    def test_task_states_pending_started_retry_success_and_failure(self):
        result = celery_lab.run("states", self.staff.pk)
        pending, slow, flaky, failing = (s["task_id"] for s in result["steps"])
        seen = {}
        deadline = _time.monotonic() + 30
        while _time.monotonic() < deadline:
            rows = self.rows()
            for task_id in (pending, slow, flaky, failing):
                state = rows[task_id]["state"]
                if state not in seen.setdefault(task_id, []):
                    seen[task_id].append(state)
            if all(rows[t]["state"] in ("SUCCESS", "FAILURE") and rows[t]["total_ms"] is not None
                   for t in (pending, slow, flaky, failing)):
                break
            _time.sleep(0.05)
        self.assertEqual(seen[pending][0], "PENDING")
        self.assertEqual(seen[pending][-1], "SUCCESS")
        self.assertIn("STARTED", seen[slow])
        self.assertIn("RETRY", seen[flaky], seen[flaky])
        self.assertEqual(seen[flaky][-1], "SUCCESS")
        self.assertEqual(seen[failing][-1], "FAILURE")
        rows = self.rows()
        self.assertGreaterEqual(rows[pending]["total_ms"], celery_lab.STATE_COUNTDOWN * 1000 - 50)
        self.assertEqual(rows[flaky]["retries"], 1)
        self.assertIn("SimulatedTaskError", rows[failing]["error"])
        self.assertEqual(celery_app.AsyncResult(failing).state, "FAILURE")

    def test_retry_uses_bounded_exponential_backoff(self):
        result = celery_lab.run("retry", self.staff.pk)
        row, seen = self.wait_for(result["steps"][0]["task_id"], timeout=40)
        self.assertEqual(row["state"], "SUCCESS")
        self.assertEqual(row["retries"], celery_lab.RETRY_FAIL_TIMES)
        self.assertEqual(row["countdowns"], [1, 2, 4])                      # min(4, 1 * 2**n)
        self.assertEqual(row["attempts"], 4)
        attempts = json.loads(celery_lab.store().hget(celery_lab.task_key(row["id"]), "attempts"))
        gaps = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
        for gap, countdown in zip(gaps, [1, 2, 4]):
            self.assertGreaterEqual(gap, countdown - 0.05, gaps)
        self.assertIn("RETRY", seen)

    def test_duplicate_delivery_applies_the_side_effect_once(self):
        result = celery_lab.run("duplicate", self.staff.pk)
        first, redelivery = result["steps"][0]["task_id"], result["steps"][3]["task_id"]
        a, _ = self.wait_for(first)
        b, _ = self.wait_for(redelivery)
        detail = [(r["id"][:8], r["attempts"], r["result"], r["queued_at"]) for r in (a, b)]
        self.assertEqual((a["attempts"], b["attempts"]), (1, 1), detail)
        outcomes = sorted([a["result"], b["result"]])
        self.assertIn("applied: True · effect count: 1", outcomes[1], detail)
        self.assertIn("applied: False · effect count: 1", outcomes[0], detail)

    def test_on_commit_task_sees_committed_and_inside_transaction_task_sees_in_progress(self):
        result = celery_lab.run("on_commit", self.staff.pk)
        right, _ = self.wait_for(result["steps"][1]["task_id"])
        wrong, _ = self.wait_for(result["steps"][2]["task_id"])
        self.assertEqual(right["result"], "transaction: committed")
        self.assertEqual(wrong["result"], "transaction: in progress")

    def test_rolled_back_transaction_sends_nothing_and_the_wrong_way_task_finds_it_aborted(self):
        result = celery_lab.run("rollback", self.staff.pk)
        self.assertEqual(result["steps"][0]["state"], "NOT SENT")
        wrong, _ = self.wait_for(result["steps"][1]["task_id"])
        self.assertEqual(wrong["result"], "transaction: aborted")
        self.assertEqual(len([r for r in self.rows().values() if r["demo"] == "rollback"]), 1)

    def test_receipt_is_generated_in_the_background_and_downloadable_only_by_its_owner(self):
        result = celery_lab.run("receipt", self.staff.pk)
        task_id = result["steps"][0]["task_id"]
        row, _ = self.wait_for(task_id)
        self.assertEqual(row["state"], "SUCCESS")
        self.assertEqual(row["download"], f"/dashboard/labs/celery/receipts/{task_id}/")
        self.client.force_login(self.staff)
        response = self.client.get(row["download"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment", response["Content-Disposition"])
        data = b"".join(response.streaming_content)
        self.assertTrue(data.startswith(b"%PDF-1.4") and pdf_xref_is_valid(data))
        self.assertIn(b"DEMO RECEIPT - SYNTHETIC DATA", data)
        self.assertIn(b"no-cache", response["Cache-Control"].encode())
        other = get_user_model().objects.create_user("celery_admin_other", password=None, is_staff=True, is_superuser=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(row["download"]).status_code, 404)
        self.client.force_login(self.make_staff("celery_plain_staff"))
        self.assertEqual(self.client.get(row["download"]).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(row["download"]).status_code, 302)

    def test_task_in_an_unconsumed_queue_stays_pending_while_the_worker_is_up(self):
        result = celery_lab.run("worker_down", self.staff.pk)
        task_id = result["steps"][0]["task_id"]
        _time.sleep(2)
        self.assertEqual(self.rows()[task_id]["state"], "PENDING")
        self.assertEqual(celery_lab.worker_status()["online"], 1)          # a worker exists, but not for that queue


@skipUnless(celery_redis_up(), CELERY_SKIP)
@skipUnless(connection.vendor == "postgresql", CELERY_SKIP)
@override_settings(CELERY_LAB_QUEUE=f"{TEST_CELERY_QUEUE}.beat")
class CeleryLabBeatIntegrationTests(CeleryLabDataMixin, TransactionTestCase):
    """REAL Celery Beat and worker processes with a 1-second schedule on test-only resources."""

    def test_beat_sends_the_lab_task_and_ticks_are_recorded_only_while_switched_on(self):
        queue = f"{TEST_CELERY_QUEUE}.beat"
        worker = CeleryProcess("worker", queue, name=f"beattest-{TEST_CELERY_BASE[-12:]}")
        beat = CeleryProcess("beat", queue, beat_seconds=1)
        try:
            worker.start("ready.")
            self.assertFalse(celery_lab.scheduler_status(self.staff.pk)["running"])
            celery_lab.run("beat_start", self.staff.pk)
            beat.start("beat: Starting...")
            deadline = _time.monotonic() + 30
            status = None
            while _time.monotonic() < deadline:
                status = celery_lab.scheduler_status(self.staff.pk)
                if status["running"] and status["ticks"] >= 2:
                    break
                _time.sleep(0.2)
            self.assertTrue(status["running"], (status, beat.tail()))
            self.assertGreaterEqual(status["ticks"], 2, (status, worker.tail()))
            ticks = [r for r in self.rows().values() if r["demo"] == "beat"]
            self.assertGreaterEqual(len(ticks), 2)
            celery_lab.run("beat_stop", self.staff.pk)
            _time.sleep(0.5)
            stopped_at = celery_lab.scheduler_status(self.staff.pk)["ticks"]
            _time.sleep(2.5)
            later = celery_lab.scheduler_status(self.staff.pk)
            self.assertEqual(later["ticks"], stopped_at)                  # Beat still sends, nothing is recorded
            self.assertLess(later["last_sent_age"], 2.5)
        finally:
            beat.stop()
            worker.stop()
            celery_lab.store().delete(celery_lab.beat_key("enabled"), celery_lab.beat_key("last_sent"),
                                      celery_lab.beat_key("last_run"))


@skipUnless(celery_redis_up(), CELERY_SKIP)
@skipUnless(connection.vendor == "postgresql", CELERY_SKIP)
@override_settings(CELERY_LAB_QUEUE=f"{TEST_CELERY_QUEUE}.views", CELERY_LAB_SLOW_SECONDS=0.3)
class CeleryLabViewTests(CeleryLabDataMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def test_page_shows_measured_metrics_every_demo_and_the_safety_note(self):
        response = self.client.get(CELERY_URL)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for name in ("worker", "broker", "results", "pending", "running", "succeeded", "failed", "retried",
                     "scheduler", "execution", "request", "comparison"):
            self.assertIn(f'data-celery-metric="{name}"', html)
        for action in celery_lab.ACTIONS:
            self.assertIn(f'name="action" value="{action}"', html)
        self.assertContains(response, "No worker")                           # none consumes the test queue
        self.assertContains(response, "Redis database 2")
        self.assertContains(response, "Redis database 3")
        self.assertContains(response, "never queued in Celery")
        self.assertContains(response, "transactional outbox")
        self.assertContains(response, "HAMRO BANK")
        self.assertContains(response, "bank/js/celery_lab.js")

    def test_every_action_redirects_and_stores_a_result(self):
        for action in celery_lab.ACTIONS:
            response = self.client.post(CELERY_URL, {"action": action})
            self.assertEqual(response.status_code, 302, action)
            self.assertEqual(response["Location"], CELERY_URL + "#lab-result")
            result = self.client.session["celery_lab_result"]
            self.assertEqual(result["action"], action)
            self.assertIsNotNone(result["request_ms"])
            page = self.client.get(CELERY_URL)
            self.assertContains(page, f"Result: {result['title']}")
        stats = self.client.session["celery_lab_stats"]                      # Clear ran last: comparison reset,
        self.assertEqual((stats["sync_request_ms"], stats["async_request_ms"], stats["speedup"]), (None, None, None))
        self.assertEqual(stats["last_action"], "Clear lab history")           # its own request time is measured
        self.assertIsNotNone(stats["last_request_ms"])

    def test_compare_stores_both_request_times(self):
        self.client.post(CELERY_URL, {"action": "compare"})
        stats = self.client.session["celery_lab_stats"]
        self.assertGreaterEqual(stats["sync_request_ms"], 300)
        self.assertLess(stats["async_request_ms"], stats["sync_request_ms"])
        self.assertGreater(stats["speedup"], 1)
        self.assertContains(self.client.get(CELERY_URL), f"{stats['speedup']}x sooner")

    def test_unknown_action_and_wrong_methods_are_refused(self):
        self.assertEqual(self.client.post(CELERY_URL, {"action": "flushall"}).status_code, 400)
        self.assertEqual(self.client.put(CELERY_URL).status_code, 405)
        self.assertNotIn("celery_lab_result", self.client.session)

    def test_status_endpoint_lists_only_the_users_own_tasks(self):
        mine = celery_lab.dispatch(lab_tasks.lab_slow_job, self.staff.pk, "async", "Mine", args=[0.1])["task_id"]
        other = get_user_model().objects.create_user("celery_admin_4", password=None, is_staff=True, is_superuser=True)
        theirs = celery_lab.dispatch(lab_tasks.lab_slow_job, other.pk, "async", "Theirs", args=[0.1])["task_id"]
        try:
            response = self.client.get(CELERY_STATUS_URL)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/json")
            self.assertIn("no-cache", response["Cache-Control"])
            data = response.json()
            self.assertEqual([t["id"] for t in data["tasks"]], [mine])
            self.assertNotIn(theirs, response.content.decode())
            self.assertEqual(data["counts"]["pending"], 1)
            self.assertEqual(data["worker"]["online"], 0)
            for key in ("broker", "results", "scheduler", "stats", "generated_at", "last_execution"):
                self.assertIn(key, data)
        finally:
            celery_lab.clear(other.pk)

    def test_status_endpoint_errors_are_json(self):
        self.assertEqual(self.client.post(CELERY_STATUS_URL).status_code, 405)
        self.client.logout()
        response = self.client.get(CELERY_STATUS_URL)
        self.assertEqual((response.status_code, response.json()), (401, {"error": "Authentication required."}))
        self.client.force_login(self.make_staff("celery_status_staff"))
        response = self.client.get(CELERY_STATUS_URL)
        self.assertEqual((response.status_code, response.json()), (403, {"error": "Superuser access only."}))

    def test_page_and_status_escape_task_text(self):
        task_id = str(uuid.uuid4())
        celery_lab.create_record(self.staff.pk, task_id, "async", "<script>alert(1)</script>", "account.tasks.lab_slow_job")
        celery_lab.mark_finished(task_id, "FAILURE", ValueError("<img src=x onerror=alert(1)>"))
        page = self.client.get(CELERY_URL).content.decode()
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        js = (ACCOUNT_DIR / "static" / "bank" / "js" / "celery_lab.js").read_text()
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "document.write"):
            self.assertNotIn(unsafe, js)


@skipUnless(celery_redis_up(), CELERY_SKIP)
@skipUnless(connection.vendor == "postgresql", CELERY_SKIP)
@override_settings(CELERY_LAB_QUEUE=f"{TEST_CELERY_QUEUE}.auth")
class CeleryLabAuthorizationTests(CeleryLabDataMixin, TransactionTestCase):
    """Only ACTIVE SUPERUSERS may see, open or use the Celery Tasks Lab, its status API and its files."""

    def setUp(self):
        super().setUp()
        self.ordinary = self.make_staff("celery_ordinary_staff")

    def lab_keys(self, user):
        client = celery_redis(settings.CELERY_RESULT_BACKEND)
        try:
            return list(client.scan_iter(match=f"{celery_lab.user_prefix(user.pk)}*"))
        finally:
            client.close()

    def test_ordinary_staff_get_403_for_the_page_every_action_and_the_status_api(self):
        self.client.force_login(self.ordinary)
        response = self.client.get(CELERY_URL)
        self.assertContains(response, "Superuser access only", status_code=403)
        self.assertContains(response, "Celery Tasks Lab is limited to active superuser accounts", status_code=403)
        self.assertNotContains(response, "Worker connection", status_code=403)
        for action in celery_lab.ACTIONS + ("not-an-action",):
            self.assertEqual(self.client.post(CELERY_URL, {"action": action}).status_code, 403, action)
        for method in ("head", "put", "delete", "patch"):
            self.assertEqual(getattr(self.client, method)(CELERY_URL).status_code, 403, method)
        self.assertEqual(self.client.get(CELERY_STATUS_URL).status_code, 403)
        self.assertNotIn("celery_lab_result", self.client.session)
        self.assertEqual(self.lab_keys(self.ordinary), [])                  # nothing was sent or recorded

    def test_link_is_hidden_from_ordinary_staff_and_shown_to_superusers(self):
        self.client.force_login(self.ordinary)
        labs = self.client.get(reverse("bank:labs"))
        self.assertEqual(labs.status_code, 200)
        self.assertNotContains(labs, CELERY_URL)
        self.assertNotContains(labs, "Celery Background Tasks")
        self.client.force_login(self.staff)
        labs = self.client.get(reverse("bank:labs"))
        self.assertContains(labs, f'href="{CELERY_URL}"')
        self.assertContains(labs, 'href="/dashboard/labs/cache/"')          # the cache lab link is kept

    def test_anonymous_inactive_and_non_staff_superusers_are_refused(self):
        response = self.client.get(CELERY_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        inactive = get_user_model().objects.create_user("celery_inactive_admin", password=None, is_staff=True,
                                                       is_superuser=True, is_active=False)
        self.client.force_login(inactive)
        for response in (self.client.get(CELERY_URL), self.client.post(CELERY_URL, {"action": "async"})):
            self.assertIn(response.status_code, (302, 403))
            self.assertNotContains(response, "Worker connection", status_code=response.status_code)
        not_staff = get_user_model().objects.create_user("celery_superuser_not_staff", password=None,
                                                        is_staff=False, is_superuser=True)
        self.client.force_login(not_staff)
        self.assertEqual(self.client.get(CELERY_URL).status_code, 403)
        self.assertEqual(self.client.post(CELERY_URL, {"action": "async"}).status_code, 403)
        self.assertEqual(self.client.get(CELERY_STATUS_URL).status_code, 403)
        self.assertEqual(self.lab_keys(inactive) + self.lab_keys(not_staff), [])

    def test_losing_superuser_status_takes_effect_on_the_next_request(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(CELERY_URL).status_code, 200)
        get_user_model().objects.filter(pk=self.staff.pk).update(is_superuser=False)
        self.assertEqual(self.client.get(CELERY_URL).status_code, 403)
        self.assertEqual(self.client.get(CELERY_STATUS_URL).status_code, 403)
        self.assertEqual(self.client.post(CELERY_URL, {"action": "async"}).status_code, 403)

    def test_receipts_are_private_to_their_owner(self):
        task_id = str(uuid.uuid4())
        celery_lab.create_record(self.staff.pk, task_id, "receipt", "Receipt", lab_tasks.lab_generate_receipt.name)
        celery_lab.write_receipt(self.staff.pk, task_id, "LAB-000777", None)
        url = f"/dashboard/labs/celery/receipts/{task_id}/"
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 405)
        for bad in ("../../etc/passwd", "not-a-task", str(uuid.uuid4())):
            self.assertEqual(self.client.get(f"/dashboard/labs/celery/receipts/{bad}/").status_code, 404, bad)
        other = get_user_model().objects.create_user("celery_admin_5", password=None, is_staff=True, is_superuser=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)              # not even its existence is revealed
        self.client.force_login(self.ordinary)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_cache_lab_keeps_its_own_403_wording(self):
        self.client.force_login(self.ordinary)
        self.assertContains(self.client.get("/dashboard/labs/cache/"),
                            "the Redis Caching Lab is limited to active superuser accounts", status_code=403)


@skipUnless(celery_redis_up(), CELERY_SKIP)
@skipUnless(connection.vendor == "postgresql", CELERY_SKIP)
@override_settings(CELERY_LAB_QUEUE=f"{TEST_CELERY_QUEUE}.layout", CELERY_LAB_SLOW_SECONDS=0.3)
class CeleryLabLayoutTests(CeleryLabDataMixin, TransactionTestCase):
    SIZES = [1440, 1024, 820, 390, 360]

    def test_no_horizontal_overflow(self):
        self.client.force_login(self.staff)
        static_root = (ACCOUNT_DIR / "static").as_uri() + "/"
        pages = {"empty": self.client.get(CELERY_URL)}
        self.client.post(CELERY_URL, {"action": "states"})
        pages["states"] = self.client.get(CELERY_URL)
        self.client.post(CELERY_URL, {"action": "duplicate"})
        pages["duplicate"] = self.client.get(CELERY_URL)
        self.client.post(CELERY_URL, {"action": "broker_down"})
        pages["broker_down"] = self.client.get(CELERY_URL)
        with tempfile.TemporaryDirectory(prefix="celery-layout-") as folder:
            paths = {}
            for name, response in pages.items():
                self.assertEqual(response.status_code, 200, name)
                html = re.sub(r'<script src="/static/bank/js/(app|sounds|live|celery_lab)\.js"[^>]*></script>', "",
                              response.content.decode())
                path = Path(folder) / f"{name}.html"
                path.write_text(html.replace('"/static/', f'"{static_root}'))
                paths[name] = path
            frames = "\n".join(f'<iframe data-page="{n}" data-width="{w}" width="{w}" height="900" src="{p.as_uri()}"></iframe>'
                               for n, p in paths.items() for w in self.SIZES)
            harness = Path(folder) / "harness.html"
            harness.write_text(LAYOUT_HARNESS % {"frames": frames, "sizes": json.dumps(self.SIZES)})
            results, tail = run_browser_harness(harness)
        self.assertIsNotNone(results, tail)
        self.assertEqual(len(results["layout"]), len(paths) * len(self.SIZES))
        for item in results["layout"]:
            self.assertLessEqual(item["overflow"], 1, item)
