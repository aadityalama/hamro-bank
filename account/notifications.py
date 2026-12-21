"""
Real-time banking notifications (Step 12).

Flow
----
    services.deposit()/withdraw()/transfer()
        inside transaction.atomic():  move money, create records
        publish_*_success(...)  ->  transaction.on_commit(send)   (only REGISTERS the send)
    COMMIT succeeds   -> Django runs send()  -> Redis channel layer group_send
    ROLLBACK happens  -> Django throws the callback away: nothing is ever sent
                            |
                            v
    NotificationConsumer.banking_event() in Daphne (any process)
        re-checks the user's session and staff access, then sends JSON to the WebSocket

Rules
-----
- Success events are published ONLY after a successful commit (on_commit).
  Failed, invalid, insufficient-balance and rolled-back operations never get one.
- Idempotency replays return before any money moves, so they publish nothing:
  one logical operation = one notification.
- Delivery is BEST-EFFORT. If Redis is down the money has still moved; the error
  is logged (without account details) and the banking call still succeeds.
- The feed is a staff-only classroom feed. Payloads contain no names, balances,
  full account numbers, cookies or tokens - only masked account numbers.
"""

import logging
import uuid

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

NOTIFICATIONS_GROUP = "banking_notifications"

DEPOSIT_SUCCESS = "banking.deposit.success"
WITHDRAWAL_SUCCESS = "banking.withdrawal.success"
TRANSFER_SUCCESS = "banking.transfer.success"


def mask_account_number(account_number):
    """ACC001 -> ****C001. Only the last 4 characters are shown."""
    account_number = str(account_number)
    return "****" + account_number[-4:] if len(account_number) > 4 else "****"


def transaction_reference(record):
    """A safe reference to a Transaction row, e.g. TXN-000042."""
    return f"TXN-{record.pk:06d}"


def _base_event(event_type, operation, amount, record):
    created = record.created_at or timezone.now()
    return {
        "event_id": str(uuid.uuid4()),
        "type": event_type,
        "operation": operation,
        "amount": str(amount),
        "success": True,
        "reference": transaction_reference(record),
        "timestamp": created.isoformat(),
    }


def build_deposit_event(record):
    event = _base_event(DEPOSIT_SUCCESS, "DEPOSIT", record.amount, record)
    event["account"] = mask_account_number(record.account.account_number)
    event["message"] = f"Deposit of {record.amount} to account {event['account']} completed."
    return event


def build_withdrawal_event(record):
    event = _base_event(WITHDRAWAL_SUCCESS, "WITHDRAWAL", record.amount, record)
    event["account"] = mask_account_number(record.account.account_number)
    event["message"] = f"Withdrawal of {record.amount} from account {event['account']} completed."
    return event


def build_transfer_event(out_record, in_record):
    """ONE event for the whole transfer (it has two Transaction rows)."""
    event = _base_event(TRANSFER_SUCCESS, "TRANSFER", out_record.amount, out_record)
    event["related_reference"] = transaction_reference(in_record)
    event["from_account"] = mask_account_number(out_record.account.account_number)
    event["to_account"] = mask_account_number(in_record.account.account_number)
    event["message"] = (
        f"Transfer of {out_record.amount} from {event['from_account']} "
        f"to {event['to_account']} completed."
    )
    return event


def send_event(event):
    """
    Push one event to every connected staff WebSocket (best-effort).
    Never raises: a delivery problem must not turn a committed payment into an error.
    """
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            logger.warning("Banking notification not sent: no channel layer configured (event_id=%s).",
                           event.get("event_id"))
            return False
        async_to_sync(channel_layer.group_send)(
            NOTIFICATIONS_GROUP,
            {"type": "banking.event", "event": event},
        )
        return True
    except Exception as error:
        # Log only safe identifiers and the error class - no accounts, amounts or URLs.
        logger.warning(
            "Banking notification delivery failed (event_id=%s, type=%s): %s",
            event.get("event_id"), event.get("type"), type(error).__name__,
        )
        return False


def publish_after_commit(event):
    """Send the event only if and when the surrounding transaction commits."""
    transaction.on_commit(lambda: send_event(event), robust=True)


def publish_deposit_success(record):
    publish_after_commit(build_deposit_event(record))


def publish_withdrawal_success(record):
    publish_after_commit(build_withdrawal_event(record))


def publish_transfer_success(out_record, in_record):
    publish_after_commit(build_transfer_event(out_record, in_record))
