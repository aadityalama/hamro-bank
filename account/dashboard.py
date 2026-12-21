"""
Read-only queries for the banking dashboard (Step 14).

Everything here only READS the database. Money is moved exclusively by
account/services.py - the dashboard never contains its own financial logic.
"""

from decimal import Decimal

from django.db.models import Count, Q, Sum

from .models import Account, Transaction
from .notifications import transaction_reference

TYPE_LABELS = {
    Transaction.DEPOSIT: "Deposit",
    Transaction.WITHDRAWAL: "Withdrawal",
    Transaction.TRANSFER_OUT: "Transfer out",
    Transaction.TRANSFER_IN: "Transfer in",
}

# Money leaving (-) or entering (+) the account, used only for display.
TYPE_DIRECTION = {
    Transaction.DEPOSIT: "in",
    Transaction.WITHDRAWAL: "out",
    Transaction.TRANSFER_OUT: "out",
    Transaction.TRANSFER_IN: "in",
}

ZERO = Decimal("0.00")


def _type_totals(transaction_type):
    totals = Transaction.objects.filter(transaction_type=transaction_type).aggregate(
        count=Count("id"), amount=Sum("amount"))
    return {"count": totals["count"], "amount": totals["amount"] or ZERO}


def financial_summary():
    """
    Totals calculated from the database on every request (never hardcoded).

    A transfer is stored as TWO rows (TRANSFER_OUT + TRANSFER_IN). Counting
    only the TRANSFER_OUT rows gives the number of LOGICAL transfers.
    """
    accounts = Account.objects.aggregate(count=Count("id"), balance=Sum("balance"))
    return {
        "total_balance": accounts["balance"] or ZERO,
        "account_count": accounts["count"],
        "deposits": _type_totals(Transaction.DEPOSIT),
        "withdrawals": _type_totals(Transaction.WITHDRAWAL),
        "transfers": _type_totals(Transaction.TRANSFER_OUT),
    }


def transaction_row(row):
    """One Transaction as a plain dict for the templates."""
    return {
        "pk": row.pk,
        "reference": transaction_reference(row),
        "account_number": row.account.account_number,
        "account_name": row.account.name,
        "type": row.transaction_type,
        "type_label": TYPE_LABELS.get(row.transaction_type, row.transaction_type),
        "direction": TYPE_DIRECTION.get(row.transaction_type, "in"),
        "amount": row.amount,
        "balance_after": row.balance_after,
        "created_at": row.created_at,
    }


def recent_transactions(limit=8):
    rows = (Transaction.objects.select_related("account")
            .order_by("-created_at", "-pk")[:limit])
    return [transaction_row(row) for row in rows]


# ---------------------------------------------------------------------------
# Step 14C: accounts pages (read-only)
# ---------------------------------------------------------------------------

MAX_SEARCH_LENGTH = 100


def clean_search(raw):
    return (raw or "").strip()[:MAX_SEARCH_LENGTH]


def accounts_page(query=""):
    """Totals for ALL accounts, plus the accounts matching the search (number or holder name)."""
    totals = Account.objects.aggregate(count=Count("id"), balance=Sum("balance"))
    accounts = Account.objects.annotate(transaction_count=Count("transactions")).order_by("account_number")
    if query:
        accounts = accounts.filter(Q(account_number__icontains=query) | Q(name__icontains=query))
    return {
        "total_accounts": totals["count"],
        "total_balance": totals["balance"] or ZERO,
        "accounts": list(accounts),
    }


def account_transactions(account, limit=10):
    rows = (account.transactions.select_related("account")
            .order_by("-created_at", "-pk")[:limit])
    return [transaction_row(row) for row in rows]


def account_choices():
    """Account data for the money forms' info panels (display only; the server re-reads it on POST)."""
    return [
        {"id": a.pk, "number": a.account_number, "name": a.name, "balance": str(a.balance)}
        for a in Account.objects.order_by("account_number")
    ]


# The six practical labs. Each maps to an existing, tested implementation.
LABS = [
    {"number": 1, "slug": "atomic", "title": "Transaction Atomic & Rollback",
     "summary": "Watch a forced failure undo every balance change inside transaction.atomic().",
     "source": "atomic_demo · services.transfer", "icon": "layers"},
    {"number": 2, "slug": "race", "title": "Race Condition",
     "summary": "Two concurrent withdrawals without locks lose an update and create a discrepancy.",
     "source": "race_demo · race_lab.unsafe_withdraw", "icon": "zap"},
    {"number": 3, "slug": "locking", "title": "Select For Update",
     "summary": "PostgreSQL row locks make the second request wait, then reject it correctly.",
     "source": "race_demo · services.get_locked_account", "icon": "lock"},
    {"number": 4, "slug": "idempotency", "title": "Idempotency",
     "summary": "Repeat a request with the same key: one transaction, one notification.",
     "source": "idempotency_demo · services.claim_idempotency_key", "icon": "repeat"},
    {"number": 5, "slug": "f-expressions", "title": "F Expressions",
     "summary": "Compare a Python read-modify-write with a database-side F() update.",
     "source": "f_expression_demo · f_expression_lab", "icon": "function"},
    {"number": 6, "slug": "websocket", "title": "WebSocket & Redis",
     "summary": "Channels, Redis groups, ping/pong, rejection of unauthorized clients.",
     "source": "notification_demo · consumers.NotificationConsumer", "icon": "radio"},
]


# ---------------------------------------------------------------------------
# Step 14E: authoritative snapshot for real-time dashboard synchronization
# ---------------------------------------------------------------------------

from django.db import connection, transaction as db_transaction
from django.db.models import Max
from django.urls import reverse
from django.utils import dateformat, timezone

LIVE_RECENT_LIMIT = 8          # same as recent_transactions() on the overview
LIVE_ACCOUNT_RECENT_LIMIT = 10  # same as account_transactions() on the account page


def _money(value):
    return f"{Decimal(value):,.2f}"


def live_row(row):
    """A recent-transaction row for the live refresh: the same fields the templates show."""
    data = transaction_row(row)
    created = timezone.localtime(data["created_at"])
    return {
        "pk": data["pk"],
        "reference": data["reference"],
        "url": reverse("bank:transaction_detail", args=[data["pk"]]),
        "account_number": data["account_number"],
        "type": data["type"],
        "type_label": data["type_label"],
        "direction": data["direction"],
        "amount": _money(data["amount"]),
        "balance_after": _money(data["balance_after"]),
        "created_at": created.isoformat(),
        "created_label": dateformat.format(created, "j M Y, H:i") + " UTC",
    }


def _totals(totals):
    return {"count": totals["count"], "amount": _money(totals["amount"])}


def live_snapshot(account_id=None):
    """
    Everything the open dashboard pages display, read from PostgreSQL in ONE read-only
    REPEATABLE READ transaction, so all figures come from the same consistent snapshot.
    Contains no holder names, no idempotency data and nothing from WebSocket events:
    the browser replaces what it shows with these values, it never adds event amounts.
    Returns None when account_id is given but no such account exists.
    """
    outermost = not connection.in_atomic_block  # SET TRANSACTION must be the first statement of a transaction
    with db_transaction.atomic():
        if outermost and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        summary = financial_summary()
        records = Transaction.objects.aggregate(count=Count("id"), latest=Max("id"))
        accounts = [
            {"id": a.pk, "balance": str(a.balance), "balance_display": _money(a.balance),
             "transaction_count": a.transaction_count}
            for a in Account.objects.annotate(transaction_count=Count("transactions")).order_by("account_number")
        ]
        data = {
            "generated_at": timezone.now().isoformat(),
            "latest_transaction_id": records["latest"],
            "summary": {
                "account_count": summary["account_count"],
                "total_balance": _money(summary["total_balance"]),
                "transaction_records": records["count"],
                "deposits": _totals(summary["deposits"]),
                "withdrawals": _totals(summary["withdrawals"]),
                "transfers": _totals(summary["transfers"]),  # TRANSFER_OUT rows: each transfer counted once
            },
            "accounts": accounts,
            "recent": [live_row(row) for row in Transaction.objects.select_related("account")
                       .order_by("-created_at", "-pk")[:LIVE_RECENT_LIMIT]],
        }
        if account_id is not None:
            current = next((a for a in accounts if a["id"] == account_id), None)
            if current is None:
                return None
            data["account"] = {
                **current,
                "recent": [live_row(row) for row in Transaction.objects.select_related("account")
                           .filter(account_id=account_id).order_by("-created_at", "-pk")[:LIVE_ACCOUNT_RECENT_LIMIT]],
            }
    return data
