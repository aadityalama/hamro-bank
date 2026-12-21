"""
Postman WebSocket practical helper (Step 13).

    python manage.py postman_practical setup              temporary accounts + users
    python manage.py postman_practical cookie             staff session cookie -> clipboard
    python manage.py postman_practical cookie --role customer   (non-staff, for the rejection test)
    python manage.py postman_practical cookie --role staff2     (second staff user, e.g. for chat)
    python manage.py postman_practical deposit|withdraw|transfer
    python manage.py postman_practical fail               insufficient balance  -> no event
    python manage.py postman_practical rollback           caller rolls back     -> no event
    python manage.py postman_practical replay             same idempotency key twice -> ONE event
    python manage.py postman_practical status
    python manage.py postman_practical cleanup

Everything runs through the REAL banking services, so the events go to the
normal Redis-backed feed that Postman is connected to. Only temporary data is
used: accounts PMPRACT-A / PMPRACT-B, users pm-practical-staff / -customer and
their sessions. ACC001 / ACC002 and the superuser are never touched.

The session cookie is NEVER printed or written to a file: it is copied to the
macOS clipboard (pbcopy) so you can paste it into Postman. cleanup deletes the
sessions (the cookie stops working) and clears the clipboard if it still
holds one of them.
"""

import subprocess
from decimal import Decimal

from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from account import services
from account.models import Account, IdempotencyRecord, Transaction

ACCOUNT_A, ACCOUNT_B = "PMPRACT-A", "PMPRACT-B"
START_A, START_B = Decimal("1000.00"), Decimal("500.00")
STAFF_USERNAME, CUSTOMER_USERNAME = "pm-practical-staff", "pm-practical-customer"
STAFF2_USERNAME = "pm-practical-staff2"
ROLE_USERNAMES = {"staff": STAFF_USERNAME, "staff2": STAFF2_USERNAME, "customer": CUSTOMER_USERNAME}
KEY_PREFIX = "PMPRACT-"
SESSION_HOURS = 2


class PracticeRollback(Exception):
    """Raised on purpose to roll back the caller's transaction."""


def copy_to_clipboard(text):
    subprocess.run(["pbcopy"], input=text, text=True, check=True)


def read_clipboard():
    return subprocess.run(["pbpaste"], capture_output=True, text=True, check=True).stdout


class Command(BaseCommand):
    help = "Temporary data and real banking operations for the Postman WebSocket practical."

    ACTIONS = ["setup", "cookie", "deposit", "withdraw", "transfer", "fail", "rollback", "replay", "status", "cleanup"]

    def add_arguments(self, parser):
        parser.add_argument("action", choices=self.ACTIONS)
        parser.add_argument("--role", choices=sorted(ROLE_USERNAMES), default="staff")
        parser.add_argument("--amount", type=Decimal)

    def handle(self, *args, action, role, amount, **options):
        getattr(self, f"do_{action}")(role=role, amount=amount)

    # --- setup / cookie -------------------------------------------------

    def do_setup(self, **_):
        if self.practice_accounts().exists() or self.practice_users().exists():
            raise CommandError("Practical data already exists. Run 'postman_practical cleanup' first.")
        Account.objects.create(account_number=ACCOUNT_A, name="Postman practical A", balance=START_A)
        Account.objects.create(account_number=ACCOUNT_B, name="Postman practical B", balance=START_B)
        User = get_user_model()
        User.objects.create_user(STAFF_USERNAME, password=None, is_staff=True)  # unusable password
        User.objects.create_user(STAFF2_USERNAME, password=None, is_staff=True)
        User.objects.create_user(CUSTOMER_USERNAME, password=None, is_staff=False)
        self.stdout.write(f"Created temporary accounts {ACCOUNT_A} ({START_A}) and {ACCOUNT_B} ({START_B}).")
        self.stdout.write(f"Created temporary users {STAFF_USERNAME} and {STAFF2_USERNAME} (staff), {CUSTOMER_USERNAME} (not staff).")
        self.stdout.write("Next: python manage.py postman_practical cookie")

    def do_cookie(self, role, **_):
        username = ROLE_USERNAMES[role]
        user = get_user_model().objects.filter(username=username).first()
        if user is None:
            raise CommandError("Run 'postman_practical setup' first.")
        session = SessionStore()
        session[SESSION_KEY] = str(user.pk)
        session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        session[HASH_SESSION_KEY] = user.get_session_auth_hash()
        session.set_expiry(SESSION_HOURS * 3600)
        session.create()  # stored directly: no login view, nobody's last_login changes
        copy_to_clipboard(f"sessionid={session.session_key}")
        self.stdout.write(
            f"A {role} session cookie was copied to the clipboard (value not shown). "
            f"Paste it as the Cookie header value. It expires in {SESSION_HOURS} hours or at cleanup."
        )

    # --- banking operations (real services) ----------------------------

    def accounts(self):
        try:
            return Account.objects.get(account_number=ACCOUNT_A), Account.objects.get(account_number=ACCOUNT_B)
        except Account.DoesNotExist:
            raise CommandError("Run 'postman_practical setup' first.")

    def do_deposit(self, amount, **_):
        a, _b = self.accounts()
        amount = amount or Decimal("250.00")
        self.report(f"Deposit {amount} to {ACCOUNT_A}", lambda: services.deposit(a.id, amount), expect_event=True)

    def do_withdraw(self, amount, **_):
        a, _b = self.accounts()
        amount = amount or Decimal("100.00")
        self.report(f"Withdraw {amount} from {ACCOUNT_A}", lambda: services.withdraw(a.id, amount), expect_event=True)

    def do_transfer(self, amount, **_):
        a, b = self.accounts()
        amount = amount or Decimal("300.00")
        self.report(f"Transfer {amount} {ACCOUNT_A} -> {ACCOUNT_B}",
                    lambda: services.transfer(a.id, b.id, amount), expect_event=True)

    def do_fail(self, **_):
        a, _b = self.accounts()
        self.report(f"Withdraw 99999.00 from {ACCOUNT_A} (more than the balance)",
                    lambda: services.withdraw(a.id, Decimal("99999.00")), expect_event=False)

    def do_rollback(self, **_):
        a, b = self.accounts()

        def transfer_then_fail():
            with transaction.atomic():
                services.transfer(a.id, b.id, Decimal("50.00"))
                raise PracticeRollback("the caller failed after the transfer, so it was all rolled back")

        self.report(f"Transfer 50.00 {ACCOUNT_A} -> {ACCOUNT_B} inside a transaction that rolls back",
                    transfer_then_fail, expect_event=False)

    def do_replay(self, **_):
        a, _b = self.accounts()
        key = f"{KEY_PREFIX}replay-{IdempotencyRecord.objects.filter(key__startswith=KEY_PREFIX).count() + 1}"
        self.stdout.write(f"Idempotency key: {key}")
        self.report("Request 1: deposit 40.00", lambda: services.deposit(a.id, Decimal("40.00"), idempotency_key=key),
                    expect_event=True)
        self.report("Request 2: the SAME request again (client retry)",
                    lambda: services.deposit(a.id, Decimal("40.00"), idempotency_key=key), expect_event=False)

    def report(self, title, operation, expect_event):
        self.stdout.write(self.style.MIGRATE_HEADING(title))
        try:
            result = operation()
            shown = " / ".join(map(str, result)) if isinstance(result, tuple) else str(result)
            self.stdout.write(f"  Service returned: {shown}")
        except (services.BankingError, PracticeRollback) as error:
            self.stdout.write(f"  Service raised {type(error).__name__}: {error}")
        expectation = "ONE banking notification" if expect_event else "NO notification"
        self.stdout.write(f"  Expected in Postman: {expectation}")
        self.show_balances()

    # --- status / cleanup ----------------------------------------------

    def show_balances(self):
        for account in self.practice_accounts().order_by("account_number"):
            self.stdout.write(f"  {account.account_number}: {account.balance}")

    def do_status(self, **_):
        self.show_balances()
        self.stdout.write(f"  Practical transactions: {Transaction.objects.filter(account__in=self.practice_accounts()).count()}")
        self.stdout.write(f"  Practical sessions: {len(self.practice_session_keys())}")

    def practice_accounts(self):
        return Account.objects.filter(account_number__in=[ACCOUNT_A, ACCOUNT_B])

    def practice_users(self):
        return get_user_model().objects.filter(username__in=list(ROLE_USERNAMES.values()))

    def practice_session_keys(self):
        user_ids = {str(pk) for pk in self.practice_users().values_list("pk", flat=True)}
        return [s.session_key for s in Session.objects.all() if s.get_decoded().get(SESSION_KEY) in user_ids]

    def do_cleanup(self, **_):
        session_keys = self.practice_session_keys()
        try:
            clipboard = read_clipboard()
        except (OSError, subprocess.CalledProcessError):
            clipboard = ""
        if any(key and key in clipboard for key in session_keys):
            copy_to_clipboard("")
            self.stdout.write("Cleared the clipboard (it still held a practical session cookie).")
        deleted = {
            "transactions": Transaction.objects.filter(account__in=self.practice_accounts()).delete()[0],
            "idempotency_records": IdempotencyRecord.objects.filter(key__startswith=KEY_PREFIX).delete()[0],
            "accounts": self.practice_accounts().delete()[0],
            "sessions": Session.objects.filter(session_key__in=session_keys).delete()[0],
            "users": self.practice_users().delete()[0],
        }
        self.stdout.write(f"Deleted practical data: {deleted}")
        self.stdout.write("Open Postman connections stay open until you disconnect them; "
                          "the next banking event would close them (session gone).")
