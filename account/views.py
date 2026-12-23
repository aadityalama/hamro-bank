"""
Banking dashboard views (Step 14A/14B, accounts and money forms: Step 14C).

Access rule for every dashboard page: the user must be authenticated, active
and staff - the same rule the WebSocket consumer uses (consumers.is_allowed_user).
  - not logged in        -> redirect to the login page
  - logged in, not staff -> 403 page (no data shown)
"""

import logging
from functools import wraps
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import views as auth_views
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.http import FileResponse, Http404, HttpResponseNotAllowed, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache

from . import cache_lab as lab
from . import celery_lab
from . import dashboard, history, operations, services
from .consumers import is_allowed_user
from .forms import DepositForm, StaffAuthenticationForm, TransferForm, WithdrawalForm
from .models import Account, Transaction

logger = logging.getLogger(__name__)

WS_PATH = "/ws/notifications/"


def staff_required(view):
    @wraps(view)
    @never_cache
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not is_allowed_user(request.user):
            return render(request, "bank/forbidden.html", status=403)
        return view(request, *args, **kwargs)
    return wrapper


def is_lab_superuser(user):
    return bool(user.is_authenticated and is_allowed_user(user) and user.is_active and user.is_superuser)


def _superuser_gate(view, message):
    @staff_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not (request.user.is_active and request.user.is_superuser):
            return render(request, "bank/forbidden.html", {
                "forbidden_title": "Superuser access only",
                "forbidden_message": message,
            }, status=403)
        return view(request, *args, **kwargs)
    return wrapper


def superuser_required(view):
    """Staff pages that only ACTIVE SUPERUSERS may open or post to (Step 14F.1 Redis Caching Lab).
    Runs after staff_required, so anonymous users go to the login page and non-staff see the 403 page.
    The check reads the user from the database on every request: removing superuser status takes effect at once."""
    return _superuser_gate(view, "the Redis Caching Lab is limited to active superuser accounts.")


def celery_superuser_required(view):
    """The same rule for the Celery Tasks Lab (Step 14F.2)."""
    return _superuser_gate(view, "the Celery Tasks Lab is limited to active superuser accounts.")


def page(request, template, nav, title, **context):
    return render(request, template, {"nav": nav, "page_title": title, "ws_path": WS_PATH, **context})


class StaffLoginView(auth_views.LoginView):
    template_name = "bank/login.html"
    authentication_form = StaffAuthenticationForm
    redirect_authenticated_user = True


@staff_required
def overview(request):
    return page(
        request, "bank/overview.html", "overview", "Overview",
        summary=dashboard.financial_summary(),
        recent=dashboard.recent_transactions(),
        labs=dashboard.LABS,
    )


@staff_required
def chat(request):
    """Single Room Chat (chat practical, Step 3). Data comes from /ws/chat/ and /api/chat/history/."""
    return page(request, "bank/chat.html", "chat", "Staff Chat",
                chat_ws_path="/ws/chat/", chat_history_url=reverse("bank:chat_history"))


@staff_required
def profile(request):
    return page(request, "bank/profile.html", "profile", "Profile",
                session_expiry=request.session.get_expiry_date())


# Sections that are built in later phases. They are real, protected pages
# (navigation works), and say honestly which step will deliver them.
UPCOMING = {
    "labs": ("Practical Labs", "14F", "Six interactive labs running safely on temporary data."),
}


def upcoming_view(key):
    title, step, description = UPCOMING[key]

    @staff_required
    def view(request):
        return page(request, "bank/upcoming.html", key, title, step=step, description=description,
                    labs=dashboard.LABS if key == "labs" else None)
    view.__name__ = f"{key}_upcoming"
    return view


# ---------------------------------------------------------------------------
# Step 14C: accounts and money operations
# ---------------------------------------------------------------------------

@staff_required
def accounts(request):
    query = dashboard.clean_search(request.GET.get("q"))
    return page(request, "bank/accounts.html", "accounts", "Accounts", query=query, **dashboard.accounts_page(query))


@staff_required
def account_detail(request, pk):
    account = get_object_or_404(Account, pk=pk)
    return page(request, "bank/account_detail.html", "accounts", account.account_number, account=account,
                recent=dashboard.account_transactions(account),
                transaction_count=account.transactions.count())


class OperationSpec:
    def __init__(self, name, title, nav, form_class, url_name):
        self.name, self.title, self.nav, self.form_class, self.url_name = name, title, nav, form_class, url_name

    def run(self, data, key):
        """The ONLY place a dashboard request reaches the money: one service call."""
        if self.name == operations.TRANSFER:
            return services.transfer(data["from_account"].pk, data["to_account"].pk, data["amount"],
                                     idempotency_key=key)
        if self.name == operations.DEPOSIT:
            return services.deposit(data["account"].pk, data["amount"], idempotency_key=key)
        return services.withdraw(data["account"].pk, data["amount"], idempotency_key=key)


SPECS = {
    operations.DEPOSIT: OperationSpec(operations.DEPOSIT, "Deposit Money", "deposit", DepositForm, "bank:deposit"),
    operations.WITHDRAWAL: OperationSpec(operations.WITHDRAWAL, "Withdraw Money", "withdrawal", WithdrawalForm,
                                         "bank:withdrawal"),
    operations.TRANSFER: OperationSpec(operations.TRANSFER, "Transfer Money", "transfer", TransferForm, "bank:transfer"),
}

ACCOUNT_FIELDS = ("account", "from_account", "to_account")


def _account_id(raw):
    """A GET prefill value (?account=3). Only used to preselect an option; never trusted for money."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 and Account.objects.filter(pk=value).exists() else None


def _replace_token(form, token):
    form.data = form.data.copy()
    form.data["token"] = token


def _fresh_balance(account):
    return Account.objects.filter(pk=account.pk).values_list("balance", flat=True).first()


def operation_view(name):
    spec = SPECS[name]

    @staff_required
    def view(request):
        if request.method not in ("GET", "HEAD", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        if request.method == "POST":
            return _handle_post(request, spec)
        return _render_get(request, spec)

    view.__name__ = name
    return view


def _render_get(request, spec):
    receipt = replayed = None
    token = request.GET.get("receipt")
    initial = {"token": operations.issue_token(request, spec.name)}
    if token:
        try:
            receipt = operations.load_receipt(
                operations.idempotency_key(request, token, spec.name, max_age=operations.RECEIPT_MAX_AGE))
        except operations.FormTokenError:
            receipt = None
        replayed = request.GET.get("replayed") == "1"
    # Optional preselection from the Accounts page shortcuts (?account=, ?from=, ?to=).
    for field, param in (("account", "account"), ("from_account", "from"), ("to_account", "to")):
        if field in spec.form_class.base_fields:
            account_id = _account_id(request.GET.get(param))
            if account_id:
                initial[field] = account_id
    if receipt:  # start the next operation on the same account(s)
        fields = ("from_account", "to_account") if spec.name == operations.TRANSFER else ("account",)
        for field, line in zip(fields, receipt.lines):
            initial.setdefault(field, line.account_id)
    form = spec.form_class(initial=initial)
    return _render(request, spec, form, receipt=receipt, replayed=replayed,
                   receipt_missing=bool(token) and receipt is None)


def _handle_post(request, spec):
    form = spec.form_class(request.POST)
    valid = form.is_valid()

    try:
        key = operations.idempotency_key(request, request.POST.get("token"), spec.name)
    except operations.FormTokenError as error:
        # Nothing ran. Hand out a fresh token so the user can review and confirm again.
        _replace_token(form, operations.issue_token(request, spec.name))
        form.add_error(None, str(error))
        return _render(request, spec, form, status=403 if not error.expired else 400)

    if not valid:
        return _render(request, spec, form, status=400)

    data = form.cleaned_data
    replay = operations.already_completed(key)
    try:
        spec.run(data, key)
    except services.InsufficientBalanceError:
        account = data.get("account") or data.get("from_account")
        form.add_error("amount", "Insufficient funds: %s has an available balance of %s. Nothing was %s."
                       % (account.account_number, f"{_fresh_balance(account):,.2f}",
                          {"deposit": "deposited", "withdrawal": "withdrawn", "transfer": "transferred"}[spec.name]))
        return _render(request, spec, form, status=409)
    except services.SameAccountTransferError:
        form.add_error("to_account", "The receiver must be a different account from the sender.")
        return _render(request, spec, form, status=400)
    except services.AccountNotFoundError:
        form.add_error(None, "One of the selected accounts no longer exists. Nothing was changed.")
        return _render(request, spec, form, status=400)
    except services.InvalidAmountError:
        # e.g. a deposit or transfer that would push a balance over the database limit
        form.add_error("amount", "This amount would take the account balance over the maximum of %s. "
                       "Nothing was changed." % f"{services.MAX_AMOUNT:,}")
        return _render(request, spec, form, status=400)
    except services.IdempotencyConflictError:
        # The same form was already used for a different request: never run it with changed data.
        _replace_token(form, operations.issue_token(request, spec.name))
        form.add_error(None, "This form was already submitted with different details, so it was not run again. "
                             "The form has been reset - check the details and confirm again.")
        return _render(request, spec, form, status=409)
    except Exception:  # database outage, unexpected bug, ... - the atomic block has rolled everything back
        logger.exception("Dashboard %s failed; the transaction was rolled back.", spec.name)
        form.add_error(None, "The operation could not be completed and nothing was changed. Please try again.")
        return _render(request, spec, form, status=500)

    # POST-Redirect-GET: the receipt page only READS the stored result.
    params = {"receipt": request.POST["token"]}
    if replay:
        params["replayed"] = "1"
    return HttpResponseRedirect(f"{reverse(spec.url_name)}?{urlencode(params)}")


def _render(request, spec, form, status=200, **context):
    form.mark_invalid_fields()
    accounts_data = dashboard.account_choices()
    by_id = {str(a["id"]): a for a in accounts_data}
    selected = {field: by_id.get(str(form[field].value() or "")) for field in ACCOUNT_FIELDS if field in form.fields}
    return render(request, "bank/operation.html", {
        "nav": spec.nav, "page_title": spec.title, "ws_path": WS_PATH,
        "op": spec.name, "form": form, "accounts_data": accounts_data, "selected": selected,
        "has_accounts": bool(accounts_data), "can_transfer": len(accounts_data) >= 2,
        "max_amount": services.MAX_AMOUNT,
        **context,
    }, status=status)


deposit = operation_view(operations.DEPOSIT)
withdrawal = operation_view(operations.WITHDRAWAL)
transfer = operation_view(operations.TRANSFER)


# ---------------------------------------------------------------------------
# Step 14D: Transaction History (read-only)
# ---------------------------------------------------------------------------

def read_only(view):
    """History pages only READ data: any method other than GET/HEAD gets 405."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method not in ("GET", "HEAD"):
            return HttpResponseNotAllowed(["GET"])
        return view(request, *args, **kwargs)
    return wrapper


@staff_required
@read_only
def transactions(request):
    today = timezone.localdate()
    form = history.HistoryFilterForm(request.GET or None, today=today)
    if form.is_bound:
        form.is_valid()  # collects errors; only the valid filters are applied
    form.mark_invalid_fields()
    filters = form.filters() if form.is_bound else {}

    queryset = history.filtered_transactions(filters, today)
    paginator = Paginator(queryset, history.PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))  # invalid or out-of-range -> a valid page
    base_query = history.querystring(filters)
    pages = [
        {"number": n, "url": "?" + history.querystring(filters, page=n)} if isinstance(n, int) else {"ellipsis": True}
        for n in paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)
    ] if paginator.num_pages > 1 else []

    return page(
        request, "bank/transactions.html", "transactions", "Transaction History",
        form=form, filters_active=bool(filters), scope=history.describe_filters(filters, today),
        summary=history.history_summary(queryset),
        rows=[history.row_view(row) for row in page_obj.object_list],
        page_obj=page_obj, paginator=paginator, pages=pages,
        prev_url="?" + history.querystring(filters, page=page_obj.previous_page_number()) if page_obj.has_previous() else None,
        next_url="?" + history.querystring(filters, page=page_obj.next_page_number()) if page_obj.has_next() else None,
        base_query=base_query, timezone_label=history.TIMEZONE_LABEL,
        total_records=Transaction.objects.count() if filters else None,
    )


@staff_required
@read_only
def transaction_detail(request, pk):
    row = get_object_or_404(Transaction.objects.select_related("account"), pk=pk)
    related = history.related_transfer(row)
    return page(
        request, "bank/transaction_detail.html", "transactions", history.transaction_reference(row),
        txn=history.row_view(row), related=history.row_view(related) if related else None,
        is_transfer=row.transaction_type in history.TRANSFER_TYPES, timezone_label=history.TIMEZONE_LABEL,
    )


# ---------------------------------------------------------------------------
# Step 14E: Live Notifications page and the real-time synchronization endpoint
# ---------------------------------------------------------------------------

@staff_required
@read_only
def notifications(request):
    """
    The page is only a shell: its feed lives in this browser tab (sessionStorage) and is
    filled by live WebSocket events. Nothing from the database is shown as a notification.
    """
    return page(request, "bank/notifications.html", "notifications", "Live Notifications")


LIVE_PARAMETERS = {"account"}


def _api_error(status, message, **headers):
    response = JsonResponse({"error": message}, status=status)
    for name, value in headers.items():
        response[name] = value
    return response


@never_cache
def live_snapshot(request):
    """
    GET /api/dashboard/live/[?account=<id>] - authoritative figures for the open dashboard page.

    Read-only, staff-only, never cached. The browser calls it after a banking event or a
    reconnect and REPLACES what it shows with these PostgreSQL values (it never adds or
    subtracts WebSocket amounts). An API: 401/403/405/400/404 come back as JSON, not redirects.
    """
    if request.method not in ("GET", "HEAD"):
        return _api_error(405, "Only GET is allowed.", Allow="GET")
    if not request.user.is_authenticated:
        return _api_error(401, "Authentication required.")
    if not is_allowed_user(request.user):
        return _api_error(403, "Staff access only.")
    unknown = sorted(set(request.GET) - LIVE_PARAMETERS)
    if unknown:
        return _api_error(400, f"Unknown parameter(s): {', '.join(unknown)}. Allowed: account.")
    account_id = None
    if "account" in request.GET:
        raw = request.GET.getlist("account")
        if len(raw) != 1 or not raw[0].isdigit() or len(raw[0]) > 12 or int(raw[0]) < 1:
            return _api_error(400, "account must be one positive account id.")
        account_id = int(raw[0])
    data = dashboard.live_snapshot(account_id)
    if data is None:
        return _api_error(404, "Account not found.")
    return JsonResponse(data)


# ---------------------------------------------------------------------------
# Step 14F.1: Redis Caching & Performance Lab (isolated demo data, lab cache keys only)
# ---------------------------------------------------------------------------

LAB_STATS_KEY = "cache_lab_stats"
LAB_RESULT_KEY = "cache_lab_result"


@superuser_required
def cache_lab_view(request):
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action not in lab.ACTIONS:
            return render(request, "bank/forbidden.html", status=400)
        stats = {**lab.empty_stats(), **request.session.get(LAB_STATS_KEY, {})}
        if action == "reset":
            stats = lab.empty_stats()
            result = {"action": "reset", "title": "Reset lab statistics", "steps": [],
                      "summary": "Your HIT and MISS counts and measured times were reset. Cached lab data was kept."}
        else:
            result = lab.run(action, request.user.pk)
            stats = lab.update_stats(stats, result)
        request.session[LAB_STATS_KEY] = stats
        request.session[LAB_RESULT_KEY] = result
        return HttpResponseRedirect(reverse("bank:cache_lab") + "#lab-result")  # POST-Redirect-GET
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "POST"])
    keys = lab.LabKeys(request.user.pk)
    cache = lab.lab_cache()
    stats = {**lab.empty_stats(), **request.session.get(LAB_STATS_KEY, {})}
    return page(request, "bank/cache_lab.html", "labs", "Redis Caching Lab",
                status=lab.connection_status(cache, keys), expiry=lab.expiration_status(cache, keys),
                backend=lab.backend_description(), ttl=lab.lab_ttl(), stats=stats, hit_rate=lab.hit_rate(stats),
                result=request.session.get(LAB_RESULT_KEY), demo_rows=lab.DEMO_ROWS,
                expiry_ttl=lab.EXPIRY_DEMO_TTL, compare_runs=lab.COMPARE_RUNS)


# ---------------------------------------------------------------------------
# Step 14F.2: Celery Background Tasks & Scheduling Lab (synthetic tasks, lab-scoped tracking)
# ---------------------------------------------------------------------------

CELERY_STATS_KEY = "celery_lab_stats"
CELERY_RESULT_KEY = "celery_lab_result"


def _celery_stats(request):
    return {**celery_lab.empty_stats(), **request.session.get(CELERY_STATS_KEY, {})}


def _attach_live_rows(result, rows):
    """Give each step of the last result the current state of its task (by task id, the user's own tasks only)."""
    if not result:
        return result
    by_id = {row["id"]: row for row in rows}
    for step in result.get("steps", []):
        step["live"] = by_id.get(step.get("task_id"))
    return result


@celery_superuser_required
def celery_lab_view(request):
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action not in celery_lab.ACTIONS:
            return render(request, "bank/forbidden.html", status=400)
        result = celery_lab.run(action, request.user.pk)
        stats = celery_lab.empty_stats() if action == "clear" else _celery_stats(request)
        request.session[CELERY_STATS_KEY] = celery_lab.update_stats(stats, result)
        request.session[CELERY_RESULT_KEY] = result
        return HttpResponseRedirect(reverse("bank:celery_lab") + "#lab-result")  # POST-Redirect-GET
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "POST"])
    snapshot = celery_lab.snapshot(request.user.pk)
    result = _attach_live_rows(request.session.get(CELERY_RESULT_KEY), snapshot["tasks"])
    return page(request, "bank/celery_lab.html", "labs", "Celery Tasks Lab", snap=snapshot, stats=_celery_stats(request),
                result=result, slow_seconds=settings.CELERY_LAB_SLOW_SECONDS,
                beat_seconds=settings.CELERY_LAB_BEAT_SECONDS,
                result_expires=settings.CELERY_RESULT_EXPIRES,
                time_limit=settings.CELERY_TASK_TIME_LIMIT,
                soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
                lab_ttl=celery_lab.ttl(), switch_minutes=celery_lab.BEAT_SWITCH_SECONDS // 60)


@never_cache
def celery_lab_status(request):
    """GET /dashboard/labs/celery/status/ - live lab figures as JSON, for the lab page. Active superusers only;
    only the requesting user's own tasks are listed. Errors come back as JSON, not redirects."""
    if request.method not in ("GET", "HEAD"):
        return _api_error(405, "Only GET is allowed.", Allow="GET")
    if not request.user.is_authenticated:
        return _api_error(401, "Authentication required.")
    if not is_lab_superuser(request.user):
        return _api_error(403, "Superuser access only.")
    data = celery_lab.snapshot(request.user.pk)
    data["stats"] = _celery_stats(request)
    return JsonResponse(data)


@celery_superuser_required
def celery_lab_receipt(request, task_id):
    """Download a demo PDF receipt. Only the superuser who created it can download it (404 for anyone else)."""
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET"])
    if not celery_lab.TASK_ID_RE.match(task_id):
        raise Http404("No such receipt.")
    try:
        record = celery_lab.store().hgetall(celery_lab.task_key(task_id))
    except celery_lab.redis.RedisError:
        return render(request, "bank/forbidden.html", {"forbidden_title": "Lab storage unavailable",
                      "forbidden_message": "the lab cannot check this receipt right now (Redis is unavailable)."}, status=503)
    if not record or record.get("owner") != str(request.user.pk) or record.get("demo") != "receipt":
        raise Http404("No such receipt.")
    path = celery_lab.receipt_path(request.user.pk, task_id)
    if not path.is_file():
        raise Http404("No such receipt.")
    return FileResponse(path.open("rb"), as_attachment=True, content_type="application/pdf",
                        filename=f"hamro-bank-demo-receipt-{task_id[:8]}.pdf")
