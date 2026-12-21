"""
Transaction History dashboard (Step 14D) - read-only queries and filter validation.

Nothing in this module writes to the database. Money is moved only by
account/services.py; this module only filters, counts and pages the
Transaction rows those services created.

Records vs operations
---------------------
A deposit or withdrawal is ONE Transaction row. A transfer is ONE operation
stored as TWO rows (TRANSFER_OUT on the sender, TRANSFER_IN on the receiver).
Summary cards therefore show both numbers:
  - records:    rows that match the filters
  - operations: logical deposits / withdrawals / transfers they belong to

Which rows belong to the same transfer?
---------------------------------------
Only a PERSISTED relationship is used: both rows of an idempotent transfer
point at the same IdempotencyRecord (Step 9). Rows are never paired by
amount, timestamp or id order - that would be guessing.
  - linked transfer rows    -> counted once per IdempotencyRecord
  - unlinked TRANSFER_OUT   -> every transfer has exactly one OUT row, so each
                               unlinked OUT row is one operation
  - unlinked TRANSFER_IN    -> its sending side cannot be proven, so it is NOT
                               counted as an extra operation (the page says so)

Time zone: the project uses TIME_ZONE = "UTC" with USE_TZ = True. All date
filters work on UTC calendar days and every time on the page is labelled UTC.
"""

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from .models import Account, Transaction
from .notifications import transaction_reference

PAGE_SIZE = 20
MAX_SEARCH_LENGTH = 100
MIN_DATE = date(2000, 1, 1)
ZERO = Decimal("0.00")

TRANSFER_TYPES = (Transaction.TRANSFER_OUT, Transaction.TRANSFER_IN)
OPPOSITE = {Transaction.TRANSFER_OUT: Transaction.TRANSFER_IN, Transaction.TRANSFER_IN: Transaction.TRANSFER_OUT}

TYPE_CHOICES = [("", "All transaction types")] + [
    (Transaction.DEPOSIT, "Deposit"),
    (Transaction.WITHDRAWAL, "Withdrawal"),
    (Transaction.TRANSFER_IN, "Transfer In"),
    (Transaction.TRANSFER_OUT, "Transfer Out"),
]
TYPE_LABELS = dict(TYPE_CHOICES[1:])
INCOMING = {Transaction.DEPOSIT, Transaction.TRANSFER_IN}
TYPE_ICONS = {Transaction.DEPOSIT: "deposit", Transaction.WITHDRAWAL: "withdraw",
              Transaction.TRANSFER_IN: "transfer", Transaction.TRANSFER_OUT: "transfer"}

PERIOD_CHOICES = [
    ("", "Any time"),
    ("today", "Today"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("month", "This month"),
    ("custom", "Custom dates"),
]
PERIOD_LABELS = dict(PERIOD_CHOICES)

# "TXN-000218", "txn-218", "TXN218" -> 218 (the reference is TXN- plus the zero-padded row id)
REFERENCE_RE = re.compile(r"^TXN-?0*(\d{1,12})$", re.IGNORECASE)


class AccountFilterField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.account_number} · {obj.name}"


class HistoryFilterForm(forms.Form):
    """GET filters. Every value is validated; invalid ones are reported and ignored."""

    q = forms.CharField(label="Search", required=False, max_length=MAX_SEARCH_LENGTH,
                        error_messages={"max_length": "Search can be at most %(limit_value)d characters."},
                        widget=forms.TextInput(attrs={"type": "search", "placeholder": "Reference, account number or holder",
                                                      "autocomplete": "off", "spellcheck": "false"}))
    type = forms.ChoiceField(label="Transaction type", required=False, choices=TYPE_CHOICES,
                             error_messages={"invalid_choice": "Choose a valid transaction type."})
    account = AccountFilterField(label="Account", required=False, empty_label="All accounts",
                                 queryset=Account.objects.order_by("account_number"),
                                 error_messages={"invalid_choice": "Choose a valid account."})
    period = forms.ChoiceField(label="Period", required=False, choices=PERIOD_CHOICES,
                               error_messages={"invalid_choice": "Choose a valid period."})
    start = forms.DateField(label="From (UTC)", required=False, widget=forms.DateInput(attrs={"type": "date"}),
                            error_messages={"invalid": "Enter a valid start date (YYYY-MM-DD)."})
    end = forms.DateField(label="To (UTC)", required=False, widget=forms.DateInput(attrs={"type": "date"}),
                          error_messages={"invalid": "Enter a valid end date (YYYY-MM-DD)."})

    def __init__(self, data=None, today=None):
        super().__init__(data)
        self.today = today or timezone.localdate()
        for name in ("start", "end"):
            self.fields[name].widget.attrs.update(min=MIN_DATE.isoformat(), max=self.today.isoformat())
        for field in self.fields.values():
            field.widget.attrs.setdefault("data-history-filter", "")

    def clean_q(self):
        return " ".join(self.cleaned_data.get("q", "").split())  # trim and collapse spaces

    def _clean_date(self, name):
        value = self.cleaned_data.get(name)
        if value and not (MIN_DATE <= value <= self.today):
            raise forms.ValidationError(
                f"Choose a date between {MIN_DATE:%d %b %Y} and today ({self.today:%d %b %Y})."
            )
        return value

    def clean_start(self):
        return self._clean_date("start")

    def clean_end(self):
        return self._clean_date("end")

    def clean(self):
        cleaned = super().clean()
        start, end, period = cleaned.get("start"), cleaned.get("end"), cleaned.get("period")
        if (start or end) and period not in ("", "custom", None):
            self.add_error("period", "Choose either a preset period or custom dates, not both.")
            cleaned["start"] = cleaned["end"] = None
        elif start and end and start > end:
            self.add_error("end", "The end date must be on or after the start date.")
            cleaned["start"] = cleaned["end"] = None
        elif period == "custom" and not (start or end):
            self.add_error("start", "Choose a start date, an end date, or both for a custom range.")
        return cleaned

    def mark_invalid_fields(self):
        for name in self.errors:
            if name in self.fields:
                attrs = self.fields[name].widget.attrs
                attrs["aria-invalid"] = "true"
                attrs["aria-describedby"] = f"id_{name}-error"

    def filters(self):
        """The VALID filter values only (an invalid field is ignored, never guessed)."""
        cleaned = getattr(self, "cleaned_data", {})
        return {name: cleaned.get(name) for name in self.fields if name not in self.errors and cleaned.get(name)}


def date_range(filters, today):
    """(first_day, last_day) in UTC for the chosen period, or (None, None)."""
    period = filters.get("period")
    if period == "today":
        return today, today
    if period == "7d":
        return today - timedelta(days=6), today
    if period == "30d":
        return today - timedelta(days=29), today
    if period == "month":
        return today.replace(day=1), today
    return filters.get("start"), filters.get("end")


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_default_timezone())


def filtered_transactions(filters, today):
    """The matching rows, newest first, with the account joined in the same query (no N+1)."""
    queryset = Transaction.objects.select_related("account")
    query = filters.get("q")
    if query:
        condition = Q(account__account_number__icontains=query) | Q(account__name__icontains=query)
        match = REFERENCE_RE.match(query)
        if match:
            condition |= Q(pk=int(match.group(1)))
        elif query.isdigit() and len(query) <= 12:
            condition |= Q(pk=int(query))
        queryset = queryset.filter(condition)
    if filters.get("type"):
        queryset = queryset.filter(transaction_type=filters["type"])
    if filters.get("account"):
        queryset = queryset.filter(account=filters["account"])
    first_day, last_day = date_range(filters, today)
    if first_day:
        queryset = queryset.filter(created_at__gte=_day_start(first_day))
    if last_day:
        queryset = queryset.filter(created_at__lt=_day_start(last_day + timedelta(days=1)))
    return queryset.order_by("-created_at", "-pk")


def history_summary(queryset):
    """Totals for the rows that match the filters (3 aggregate queries, whatever the table size)."""
    rows = queryset.order_by()
    t = rows.aggregate(
        records=Count("pk"),
        deposit_count=Count("pk", filter=Q(transaction_type=Transaction.DEPOSIT)),
        deposit_amount=Sum("amount", filter=Q(transaction_type=Transaction.DEPOSIT)),
        withdrawal_count=Count("pk", filter=Q(transaction_type=Transaction.WITHDRAWAL)),
        withdrawal_amount=Sum("amount", filter=Q(transaction_type=Transaction.WITHDRAWAL)),
        transfer_records=Count("pk", filter=Q(transaction_type__in=TRANSFER_TYPES)),
        unlinked_out_count=Count("pk", filter=Q(transaction_type=Transaction.TRANSFER_OUT,
                                                idempotency_record__isnull=True)),
        unlinked_out_amount=Sum("amount", filter=Q(transaction_type=Transaction.TRANSFER_OUT,
                                                   idempotency_record__isnull=True)),
        unlinked_in_count=Count("pk", filter=Q(transaction_type=Transaction.TRANSFER_IN,
                                               idempotency_record__isnull=True)),
    )
    # Linked transfers: one operation per IdempotencyRecord, even when BOTH of its rows match.
    linked = (rows.filter(transaction_type__in=TRANSFER_TYPES, idempotency_record__isnull=False)
              .values("idempotency_record_id").annotate(operation_amount=Max("amount"))
              .aggregate(operations=Count("idempotency_record_id"), amount=Sum("operation_amount")))
    transfer_operations = linked["operations"] + t["unlinked_out_count"]
    return {
        "records": t["records"],
        "operations": t["deposit_count"] + t["withdrawal_count"] + transfer_operations,
        "deposits": {"count": t["deposit_count"], "amount": t["deposit_amount"] or ZERO},
        "withdrawals": {"count": t["withdrawal_count"], "amount": t["withdrawal_amount"] or ZERO},
        "transfers": {"count": transfer_operations,
                      "amount": (linked["amount"] or ZERO) + (t["unlinked_out_amount"] or ZERO),
                      "records": t["transfer_records"], "unlinked_in": t["unlinked_in_count"]},
    }


def row_view(row):
    """One Transaction for display. Contains no idempotency key, token or session data."""
    incoming = row.transaction_type in INCOMING
    return {
        "pk": row.pk,
        "reference": transaction_reference(row),
        "type": row.transaction_type,
        "type_label": TYPE_LABELS.get(row.transaction_type, row.transaction_type),
        "icon": TYPE_ICONS.get(row.transaction_type, "history"),
        "direction": "in" if incoming else "out",
        "sign": "+" if incoming else "−",
        "account_id": row.account_id,
        "account_number": row.account.account_number,
        "account_name": row.account.name,
        "amount": row.amount,
        "balance_after": row.balance_after,
        "created_at": row.created_at,
    }


def related_transfer(row):
    """The other side of a transfer, ONLY through the stored IdempotencyRecord link; otherwise None."""
    if row.transaction_type not in OPPOSITE or row.idempotency_record_id is None:
        return None
    return (Transaction.objects.select_related("account")
            .filter(idempotency_record_id=row.idempotency_record_id, transaction_type=OPPOSITE[row.transaction_type])
            .exclude(pk=row.pk).first())


def describe_filters(filters, today):
    """Human-readable scope line for the summary cards."""
    parts = []
    if filters.get("q"):
        parts.append(f"search “{filters['q']}”")
    if filters.get("type"):
        parts.append(TYPE_LABELS[filters["type"]])
    if filters.get("account"):
        parts.append(filters["account"].account_number)
    first_day, last_day = date_range(filters, today)
    if filters.get("period") and filters["period"] != "custom":
        parts.append(f"{PERIOD_LABELS[filters['period']]} ({first_day:%d %b %Y} – {last_day:%d %b %Y} UTC)")
    elif first_day and last_day:
        parts.append(f"{first_day:%d %b %Y} – {last_day:%d %b %Y} UTC")
    elif first_day:
        parts.append(f"from {first_day:%d %b %Y} UTC")
    elif last_day:
        parts.append(f"up to {last_day:%d %b %Y} UTC")
    return parts


def querystring(filters, **extra):
    """Rebuild the URL query from VALIDATED filters only (used by pagination and links)."""
    params = {}
    for name in ("q", "type", "account", "period", "start", "end"):
        value = filters.get(name)
        if value:
            params[name] = value.pk if isinstance(value, Account) else value.isoformat() if isinstance(value, date) else value
    params.update({k: v for k, v in extra.items() if v})
    return urlencode(params)


TIMEZONE_LABEL = settings.TIME_ZONE
