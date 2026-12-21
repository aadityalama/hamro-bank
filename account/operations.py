"""
Dashboard money forms (Step 14C): form tokens, idempotency keys and receipts.

The dashboard never changes a balance itself. A form POST is turned into ONE
call to services.deposit(), services.withdraw() or services.transfer(), which
keep doing all the real work: transaction.atomic(), select_for_update() row
locks (lowest id first for transfers), Decimal validation, database
constraints, idempotency records and on-commit notifications.

How a form submission becomes exactly-once
------------------------------------------
1. GET  /dashboard/deposit/  -> the server signs a FORM TOKEN and puts it in a
   hidden field. The token holds: user id, operation, a tag derived from the
   session key, and a random nonce. It is signed with SECRET_KEY, so the
   browser cannot forge or change it, and it expires (FORM_MAX_AGE).
2. POST -> the server checks the signature, age, user, operation and session,
   then derives the idempotency key   web:<operation>:<user id>:<nonce>
   and passes it to the service. The key is never taken from the browser.
3. The SAME form submitted twice (double-click, refresh, retry, two requests
   at the same moment) carries the same token -> the same key -> the service
   moves the money once and returns the stored result for the duplicate.
   The same token with DIFFERENT data -> IdempotencyConflictError.
4. Success -> redirect (POST-Redirect-GET) to  ?receipt=<token>.  The receipt
   is read back from PostgreSQL (IdempotencyRecord + its Transaction rows), so
   refreshing that page only re-reads data; it never repeats the operation.

JavaScript only disables the button while submitting. It is a convenience,
not the protection: the protection is the server-side key above.
"""

import logging
import re
import uuid
from dataclasses import dataclass

from django.core import signing
from django.utils.crypto import salted_hmac

from .models import IdempotencyRecord, Transaction
from .notifications import transaction_reference

logger = logging.getLogger(__name__)

DEPOSIT = "deposit"
WITHDRAWAL = "withdrawal"
TRANSFER = "transfer"
OPERATIONS = (DEPOSIT, WITHDRAWAL, TRANSFER)

TOKEN_SALT = "account.operations.form-token"
FORM_MAX_AGE = 2 * 60 * 60        # a form may be submitted up to 2 hours after it was opened
RECEIPT_MAX_AGE = 24 * 60 * 60    # a receipt link works for 24 hours (same user and session only)
MAX_TOKEN_LENGTH = 400
NONCE_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class FormTokenError(Exception):
    """The hidden form token is missing, forged, expired or belongs to someone else."""

    def __init__(self, message, expired=False):
        super().__init__(message)
        self.expired = expired


def session_tag(request):
    """A short HMAC of the session key: binds tokens to this login session without revealing the key."""
    if not request.session.session_key:
        request.session.save()  # make sure a key exists (normally it already does after login)
    return salted_hmac("account.operations.session", request.session.session_key).hexdigest()[:20]


def issue_token(request, operation):
    assert operation in OPERATIONS
    payload = {"u": request.user.pk, "o": operation, "s": session_tag(request), "n": uuid.uuid4().hex}
    return signing.dumps(payload, salt=TOKEN_SALT)


def idempotency_key(request, token, operation, max_age=FORM_MAX_AGE):
    """Verify a token and return the server-side idempotency key it stands for."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        raise FormTokenError("This form is missing its security token. Reload the page and try again.")
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=max_age)
    except signing.SignatureExpired:
        raise FormTokenError("This form has expired. It has been refreshed - check the details and confirm again.",
                             expired=True)
    except signing.BadSignature:
        raise FormTokenError("This form could not be verified. It has been refreshed - check the details and confirm again.")

    if (not isinstance(data, dict)
            or data.get("u") != request.user.pk
            or data.get("o") != operation
            or data.get("s") != session_tag(request)
            or not isinstance(data.get("n"), str)
            or not NONCE_PATTERN.match(data["n"])):
        raise FormTokenError("This form belongs to a different session or operation. It has been refreshed - "
                             "check the details and confirm again.")
    return f"web:{operation}:{request.user.pk}:{data['n']}"


def already_completed(key):
    """True if this key already has a stored successful result (used only to label a replay)."""
    return IdempotencyRecord.objects.filter(key=key, response__isnull=False).exists()


@dataclass
class ReceiptLine:
    account_id: int
    reference: str
    account_number: str
    account_name: str
    transaction_type: str
    balance_after: object


@dataclass
class Receipt:
    operation: str
    amount: object
    created_at: object
    lines: list

    @property
    def reference(self):
        return self.lines[0].reference

    @property
    def related_reference(self):
        return self.lines[1].reference if len(self.lines) > 1 else None


TYPE_ORDER = {Transaction.DEPOSIT: 0, Transaction.WITHDRAWAL: 0, Transaction.TRANSFER_OUT: 0, Transaction.TRANSFER_IN: 1}


def load_receipt(key):
    """Read a completed operation back from PostgreSQL. Returns None if there is nothing to show."""
    record = IdempotencyRecord.objects.filter(key=key, response__isnull=False).first()
    if record is None:
        return None
    rows = sorted(record.transactions.select_related("account"),
                  key=lambda row: (TYPE_ORDER.get(row.transaction_type, 9), row.pk))
    if not rows:
        return None
    return Receipt(
        operation=record.operation,
        amount=rows[0].amount,
        created_at=rows[0].created_at,
        lines=[ReceiptLine(row.account_id, transaction_reference(row), row.account.account_number, row.account.name,
                           row.transaction_type, row.balance_after) for row in rows],
    )
