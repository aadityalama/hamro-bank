"""
Simple banking operations for the classroom practical.

Every function wraps its database work in transaction.atomic(). That makes the
work "all or nothing": if any step raises an exception, every change made
inside the block is rolled back.

Concurrency safety (Step 8)
--------------------------
transaction.atomic() alone does NOT prevent race conditions (see race_lab.py
for the unsafe version and the "lost update" it causes).

So every function here first LOCKS the account row with select_for_update(),
inside the atomic block, BEFORE it reads and checks the balance:

    SELECT ... FROM account_account WHERE id = ... FOR UPDATE

If another transaction already holds that lock, PostgreSQL makes us WAIT until
it commits or rolls back. Then we read the fresh, up-to-date balance. The lock
is released automatically when the atomic block ends (COMMIT or ROLLBACK).

Transfers lock two rows. To avoid deadlocks, they always lock the account with
the lower id first, no matter which direction the money moves.

Note: SQLite ignores select_for_update(). Real row locking needs PostgreSQL.

Duplicate payment prevention (Step 9)
-------------------------------------
Every function accepts an optional idempotency_key. The client picks a unique
key per payment (for example a UUID) and sends the SAME key when it retries.

    1st request with key K -> the money moves, the result is stored with K
    same request again     -> nothing moves, the stored result is returned
    same K, different data -> rejected with IdempotencyConflictError

How it works, inside the same atomic block:
    1. INSERT the key into IdempotencyRecord (the key column is UNIQUE).
       If another request with the same key is still running, PostgreSQL
       makes this INSERT wait. When that request commits, our INSERT fails
       with a unique violation, so we read its stored result instead.
    2. Lock the account rows and move the money (Step 8, unchanged).
    3. Save the result on the IdempotencyRecord.
If anything fails, the key is rolled back too, so a retry can run normally.

Calls without an idempotency_key behave exactly as before.

Real-time notifications (Step 12)
---------------------------------
After a successful operation, each function registers ONE notification with
notifications.publish_*_success(). It is sent with transaction.on_commit(),
so it goes out only if the database COMMIT succeeds. Rollbacks, errors and
idempotency replays never publish anything.
"""

import hashlib
import json
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction

from . import notifications
from .models import Account, IdempotencyRecord, Transaction

# These match the DecimalField(max_digits=12, decimal_places=2) fields in models.py.
TWO_PLACES = Decimal("0.01")
MAX_AMOUNT = Decimal("9999999999.99")  # 10 digits before the point + 2 after = 12 digits
MAX_KEY_LENGTH = 100  # matches IdempotencyRecord.key max_length


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BankingError(Exception):
    """Base class for all banking errors in this app."""


class InvalidAmountError(BankingError):
    pass


class InsufficientBalanceError(BankingError):
    pass


class SameAccountTransferError(BankingError):
    pass


class AccountNotFoundError(BankingError):
    pass


class InvalidIdempotencyKeyError(BankingError):
    pass


class IdempotencyConflictError(BankingError):
    """The key was already used for a DIFFERENT request."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def validate_amount(amount):
    """Turn the input into a safe Decimal amount, or raise InvalidAmountError."""
    # Floats like 0.1 cannot be stored exactly, so we do not accept them for money.
    if isinstance(amount, bool) or isinstance(amount, float):
        raise InvalidAmountError("Amount must be a Decimal, an int or a string, not a float or bool.")

    try:
        amount = Decimal(str(amount).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise InvalidAmountError(f"Amount {amount!r} is not a valid number.")

    if not amount.is_finite():
        raise InvalidAmountError("Amount must be a finite number (not NaN or Infinity).")
    if amount <= 0:
        raise InvalidAmountError("Amount must be greater than zero.")
    if amount != amount.quantize(TWO_PLACES):
        raise InvalidAmountError("Amount can have at most 2 decimal places.")
    if amount > MAX_AMOUNT:
        raise InvalidAmountError(f"Amount cannot be more than {MAX_AMOUNT}.")

    return amount.quantize(TWO_PLACES)


def get_locked_account(account_id):
    """
    Read an account AND lock its row until the current transaction ends.
    Must be called inside transaction.atomic().
    """
    try:
        return Account.objects.select_for_update().get(pk=account_id)
    except Account.DoesNotExist:
        raise AccountNotFoundError(f"Account with id {account_id} does not exist.")


def check_max_balance(new_balance):
    if new_balance > MAX_AMOUNT:
        raise InvalidAmountError(f"Balance cannot be more than {MAX_AMOUNT}.")


# ---------------------------------------------------------------------------
# Idempotency helpers
# ---------------------------------------------------------------------------

def validate_idempotency_key(key):
    if not isinstance(key, str) or not key.strip():
        raise InvalidIdempotencyKeyError("Idempotency key must be a non-empty string.")
    if len(key) > MAX_KEY_LENGTH:
        raise InvalidIdempotencyKeyError(f"Idempotency key can be at most {MAX_KEY_LENGTH} characters.")
    return key


def make_fingerprint(operation, request_data):
    """A SHA-256 hash of the request, so the same key with different data can be detected."""
    canonical = json.dumps({"operation": operation, **request_data}, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def claim_idempotency_key(key, operation, request_data):
    """
    Must be called inside transaction.atomic(), BEFORE any account is locked.

    Returns (record, previous_response):
      - (None, None)        no key given: run normally, nothing is remembered
      - (new_record, None)  first time we see this key: run the operation
      - (old_record, dict)  key already used for this same request: return dict
    Raises IdempotencyConflictError if the key was used for a different request.
    """
    if key is None:
        return None, None

    key = validate_idempotency_key(key)
    fingerprint = make_fingerprint(operation, request_data)

    try:
        # Savepoint: if the INSERT fails, only this small part is rolled back.
        # If another transaction inserted the same key and has not finished yet,
        # PostgreSQL makes this INSERT WAIT until that transaction ends.
        with transaction.atomic():
            record = IdempotencyRecord.objects.create(
                key=key,
                operation=operation,
                request_data=request_data,
                request_fingerprint=fingerprint,
            )
        return record, None
    except IntegrityError:
        # The UNIQUE constraint stopped a second record: this key was already used.
        existing = IdempotencyRecord.objects.filter(key=key).first()
        if existing is None:
            raise  # some other integrity problem, not a duplicate key

    if existing.request_fingerprint != fingerprint:
        raise IdempotencyConflictError(
            f"Idempotency key {key!r} was already used for a different request "
            f"({existing.operation} {existing.request_data})."
        )
    return existing, existing.response


def save_response(record, response):
    """Store the successful result so retries can get the same answer."""
    if record is not None:
        record.response = response
        record.save(update_fields=["response"])


# ---------------------------------------------------------------------------
# Banking operations
# ---------------------------------------------------------------------------

def deposit(account_id, amount, idempotency_key=None):
    amount = validate_amount(amount)
    request_data = {"account_id": str(account_id), "amount": str(amount)}

    with transaction.atomic():
        record, previous = claim_idempotency_key(idempotency_key, IdempotencyRecord.DEPOSIT, request_data)
        if previous is not None:
            return Decimal(previous["balance"])  # duplicate request: no money moves

        account = get_locked_account(account_id)  # waits here if someone else holds the lock

        new_balance = account.balance + amount
        check_max_balance(new_balance)

        account.balance = new_balance
        account.save(update_fields=["balance"])

        deposit_record = Transaction.objects.create(
            account=account,
            transaction_type=Transaction.DEPOSIT,
            amount=amount,
            balance_after=account.balance,
            idempotency_record=record,
        )
        save_response(record, {"balance": str(account.balance)})
        notifications.publish_deposit_success(deposit_record)  # sent only after COMMIT

    return account.balance


def withdraw(account_id, amount, idempotency_key=None):
    amount = validate_amount(amount)
    request_data = {"account_id": str(account_id), "amount": str(amount)}

    with transaction.atomic():
        record, previous = claim_idempotency_key(idempotency_key, IdempotencyRecord.WITHDRAWAL, request_data)
        if previous is not None:
            return Decimal(previous["balance"])  # duplicate request: no money moves

        account = get_locked_account(account_id)  # waits here if someone else holds the lock

        # Safe: nobody else can change this balance until we commit.
        if account.balance < amount:
            raise InsufficientBalanceError(
                f"Insufficient balance: account {account.account_number} has "
                f"{account.balance}, tried to withdraw {amount}."
            )

        account.balance = account.balance - amount
        account.save(update_fields=["balance"])

        withdrawal_record = Transaction.objects.create(
            account=account,
            transaction_type=Transaction.WITHDRAWAL,
            amount=amount,
            balance_after=account.balance,
            idempotency_record=record,
        )
        save_response(record, {"balance": str(account.balance)})
        notifications.publish_withdrawal_success(withdrawal_record)  # sent only after COMMIT

    return account.balance


def transfer(from_account_id, to_account_id, amount, idempotency_key=None):
    amount = validate_amount(amount)

    if from_account_id == to_account_id:
        raise SameAccountTransferError("Cannot transfer money to the same account.")

    request_data = {
        "from_account_id": str(from_account_id),
        "to_account_id": str(to_account_id),
        "amount": str(amount),
    }

    # One atomic block for the WHOLE transfer: either every step below
    # is saved, or none of them is.
    with transaction.atomic():
        record, previous = claim_idempotency_key(idempotency_key, IdempotencyRecord.TRANSFER, request_data)
        if previous is not None:
            # Duplicate request: no money moves, return the original result.
            return Decimal(previous["sender_balance"]), Decimal(previous["receiver_balance"])

        # Lock BOTH rows, always lowest id first. If A->B and B->A run at the
        # same time, both try to lock the same row first, so one simply waits
        # for the other instead of each holding one lock and waiting forever
        # for the other one (a deadlock).
        first_id, second_id = sorted([from_account_id, to_account_id])
        locked = {
            first_id: get_locked_account(first_id),
            second_id: get_locked_account(second_id),
        }
        sender = locked[from_account_id]
        receiver = locked[to_account_id]

        if sender.balance < amount:
            raise InsufficientBalanceError(
                f"Insufficient balance: account {sender.account_number} has "
                f"{sender.balance}, tried to transfer {amount}."
            )

        new_receiver_balance = receiver.balance + amount
        check_max_balance(new_receiver_balance)

        # Step 1: take money from the sender.
        sender.balance = sender.balance - amount
        sender.save(update_fields=["balance"])

        # Step 2: give money to the receiver.
        # If anything fails from here on, Step 1 is rolled back too.
        receiver.balance = new_receiver_balance
        receiver.save(update_fields=["balance"])

        # Step 3: record both sides of the transfer.
        out_record = Transaction.objects.create(
            account=sender,
            transaction_type=Transaction.TRANSFER_OUT,
            amount=amount,
            balance_after=sender.balance,
            idempotency_record=record,
        )
        in_record = Transaction.objects.create(
            account=receiver,
            transaction_type=Transaction.TRANSFER_IN,
            amount=amount,
            balance_after=receiver.balance,
            idempotency_record=record,
        )
        save_response(record, {
            "sender_balance": str(sender.balance),
            "receiver_balance": str(receiver.balance),
        })
        # ONE notification for the whole transfer, sent only after COMMIT.
        notifications.publish_transfer_success(out_record, in_record)

    return sender.balance, receiver.balance
