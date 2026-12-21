"""
F expression lab (Step 10).

This module is for LEARNING and comparison. The real banking code is still
services.py (row locking + idempotency). Nothing here replaces it.

Python read-modify-save (unsafe under concurrency)
--------------------------------------------------
    account = Account.objects.get(pk=1)      # Python reads 10000
    account.balance = account.balance + 1000 # Python computes 11000
    account.save()                           # SQL: UPDATE ... SET balance = 11000

The NEW value is calculated in Python from a value that may already be out of
date. Ten concurrent deposits can all read 10000 and all write 11000.

F expression (database-level arithmetic)
----------------------------------------
    Account.objects.filter(pk=1).update(balance=F("balance") + 1000)
    # SQL: UPDATE ... SET balance = (balance + 1000) WHERE id = 1

F("balance") means "the balance column, as it is in the database at the
moment of the UPDATE". PostgreSQL computes the new value itself, using the
latest committed balance, and the UPDATE locks the row until COMMIT. Ten
concurrent deposits always add up: 10000 + 10 x 1000 = 20000.

Conditional F expression (no overdraft)
---------------------------------------
    Account.objects.filter(pk=1, balance__gte=3000).update(balance=F("balance") - 3000)
    # SQL: UPDATE ... SET balance = (balance - 3000) WHERE id = 1 AND balance >= 3000

The check and the change happen in ONE statement. If another withdrawal
committed first, PostgreSQL re-checks "balance >= 3000" against the new value
before updating. update() returns how many rows changed: 0 means "rejected".

Remember: after update(), Python objects you already have are STALE. Always
read the account again from the database before using its balance.
"""

from django.db import transaction
from django.db.models import F

from .models import Account, Transaction
from .services import (
    MAX_AMOUNT,
    AccountNotFoundError,
    InsufficientBalanceError,
    InvalidAmountError,
    validate_amount,
)


# ---------------------------------------------------------------------------
# For comparison only: Python read-modify-save (DELIBERATELY UNSAFE)
# ---------------------------------------------------------------------------

def unsafe_python_deposit(account_id, amount, after_read=None):
    """
    Deposit by reading the balance into Python, adding, and saving it back.

    WARNING: deliberately unsafe, for the classroom comparison only.
    after_read: optional function called after the balance is read, so the demo
    and tests can make all deposits read the same balance before any of them writes.
    """
    amount = validate_amount(amount)

    with transaction.atomic():
        account = Account.objects.get(pk=account_id)  # plain SELECT, no lock
        if after_read is not None:
            after_read(account.balance)

        account.balance = account.balance + amount     # computed in PYTHON
        account.save(update_fields=["balance"])        # UPDATE ... SET balance = <number>

        Transaction.objects.create(
            account=account,
            transaction_type=Transaction.DEPOSIT,
            amount=amount,
            balance_after=account.balance,
        )

    return account.balance


# ---------------------------------------------------------------------------
# Safe: database-level arithmetic with F expressions
# ---------------------------------------------------------------------------

def f_deposit(account_id, amount):
    """Deposit with UPDATE ... SET balance = balance + amount."""
    amount = validate_amount(amount)

    with transaction.atomic():
        # The condition keeps the result inside the DecimalField limit.
        rows_changed = Account.objects.filter(
            pk=account_id,
            balance__lte=MAX_AMOUNT - amount,
        ).update(balance=F("balance") + amount)

        if rows_changed == 0:
            if not Account.objects.filter(pk=account_id).exists():
                raise AccountNotFoundError(f"Account with id {account_id} does not exist.")
            raise InvalidAmountError(f"Balance cannot be more than {MAX_AMOUNT}.")

        # Read the REAL new balance from the database. Our UPDATE still holds
        # the row lock, so nobody else can change it before we commit.
        account = Account.objects.get(pk=account_id)

        Transaction.objects.create(
            account=account,
            transaction_type=Transaction.DEPOSIT,
            amount=amount,
            balance_after=account.balance,
        )

    return account.balance


def f_withdraw(account_id, amount):
    """Withdraw with UPDATE ... SET balance = balance - amount WHERE balance >= amount."""
    amount = validate_amount(amount)

    with transaction.atomic():
        # Check and change in ONE statement: no separate "read, then decide" step.
        rows_changed = Account.objects.filter(
            pk=account_id,
            balance__gte=amount,
        ).update(balance=F("balance") - amount)

        if rows_changed == 0:
            current = Account.objects.filter(pk=account_id).values_list("balance", flat=True).first()
            if current is None:
                raise AccountNotFoundError(f"Account with id {account_id} does not exist.")
            raise InsufficientBalanceError(
                f"Insufficient balance: account has {current}, tried to withdraw {amount}."
            )

        account = Account.objects.get(pk=account_id)  # fresh value, still locked by our UPDATE

        Transaction.objects.create(
            account=account,
            transaction_type=Transaction.WITHDRAWAL,
            amount=amount,
            balance_after=account.balance,
        )

    return account.balance
