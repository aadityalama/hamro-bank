"""
Classroom demo: real-time banking notifications over WebSockets (Step 12).

Run with:  python manage.py notification_demo

Two authenticated staff WebSocket clients are connected to the REAL ASGI
application (origin check + session authentication + NotificationConsumer),
through the Redis channel layer. Then:

  1. Successful deposit     -> both clients receive banking.deposit.success
  2. Successful withdrawal  -> both clients receive banking.withdrawal.success
  3. Successful transfer    -> both clients receive ONE banking.transfer.success
  4. Failed withdrawal      -> (insufficient balance) nobody receives anything
  5. Rolled-back transfer   -> the caller's transaction rolls back: nothing sent
  6. Idempotency replay     -> same key sent again: no duplicate notification
  7. Unauthorized client    -> a non-staff user is rejected and never subscribed

Isolation: the demo uses its own Redis key prefix (bankpractice:demo:<run>),
so its events never reach the live dev server's group. It creates temporary
accounts, users and sessions (NOTIFY-DEMO-<run>...) and deletes exactly those,
plus only the Redis keys under its own prefix. Redis is never flushed.
"""

import json
import uuid
from decimal import Decimal

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.test.utils import override_settings

from account import services
from account.models import Account, IdempotencyRecord, Transaction
from account.notifications import NOTIFICATIONS_GROUP
from bankpractice.test_runner import REDIS_BACKEND, delete_keys_with_prefix, isolated_channel_layers

DEMO_PREFIX = "NOTIFY-DEMO-"
PATH = "/ws/notifications/"
HEADERS = [(b"host", b"127.0.0.1:8001"), (b"origin", b"http://127.0.0.1:8001")]
QUIET_SECONDS = 1.0  # how long we wait to prove "nothing arrived"


class DemoRollback(Exception):
    """Raised on purpose to roll back the caller's transaction in part 5."""


class Command(BaseCommand):
    help = "Show real-time banking notifications reaching authenticated staff WebSocket clients."

    def handle(self, *args, **options):
        if settings.CHANNEL_LAYERS["default"]["BACKEND"] != REDIS_BACKEND:
            raise CommandError("This demo needs the Redis channel layer (CHANNEL_LAYER_BACKEND=redis in .env).")

        self.run_id = uuid.uuid4().hex[:6].upper()
        self.redis_prefix = f"bankpractice:demo:{self.run_id.lower()}"
        self.account_ids, self.user_ids, self.session_keys, self.keys = [], [], [], []

        before = self.snapshot()
        try:
            with override_settings(CHANNEL_LAYERS=isolated_channel_layers(self.redis_prefix)):
                async_to_sync(self.run_demo)()
        finally:
            self.title("Cleanup")
            self.stdout.write(f"Deleted this run's demo data: {self.delete_this_runs_data()}")
            self.stdout.write(f"Deleted Redis keys under {self.redis_prefix}: {delete_keys_with_prefix(self.redis_prefix)}")
            after = self.snapshot()
            for label in before:
                self.stdout.write(f"{label} unchanged: {before[label] == after[label]}")

    # ------------------------------------------------------------------

    async def run_demo(self):
        alice, bob = await database_sync_to_async(self.create_accounts)()
        staff_1, staff_2, customer = await database_sync_to_async(self.create_users)()

        self.title("Connecting WebSocket clients")
        self.stdout.write(f"  Channel layer: Redis, isolated prefix {self.redis_prefix}")
        clients = {}
        for name, user in (("Staff client A", staff_1), ("Staff client B", staff_2)):
            communicator, connected, _ = await self.connect(user)
            welcome = await communicator.receive_json_from(timeout=5)
            self.stdout.write(f"  {name}: connected={connected}  first message: {json.dumps(welcome)}")
            clients[name] = communicator

        try:
            await self.part("1. Successful deposit of 250.00", clients,
                            lambda: services.deposit(alice.id, Decimal("250.00")), expect_event=True)
            await self.part("2. Successful withdrawal of 100.00", clients,
                            lambda: services.withdraw(alice.id, Decimal("100.00")), expect_event=True)
            await self.part("3. Successful transfer of 300.00 (two database rows, ONE notification)", clients,
                            lambda: services.transfer(alice.id, bob.id, Decimal("300.00")), expect_event=True)
            await self.part("4. Failed withdrawal of 99999.00 (insufficient balance)", clients,
                            lambda: services.withdraw(alice.id, Decimal("99999.00")), expect_event=False)
            await self.part("5. Transfer of 50.00 whose surrounding transaction is rolled back", clients,
                            lambda: self.rolled_back_transfer(alice.id, bob.id), expect_event=False)

            key = self.new_key("replay")
            await self.part(f"6a. Deposit of 40.00 with idempotency key {key}", clients,
                            lambda: services.deposit(alice.id, Decimal("40.00"), idempotency_key=key), expect_event=True)
            await self.part("6b. The SAME request again (client retry) -> replay, no duplicate", clients,
                            lambda: services.deposit(alice.id, Decimal("40.00"), idempotency_key=key), expect_event=False)

            self.title("7. Unauthorized client (logged-in, but not staff)")
            _, connected, code = await self.connect(customer)
            self.stdout.write(f"  Customer connection accepted: {connected}  close code: {code}")
            self.stdout.write("  It never joined the group, so it cannot receive any banking event.")

            self.title("Final demo balances")
            for account in (alice, bob):
                balance = await database_sync_to_async(lambda pk=account.pk: Account.objects.get(pk=pk).balance)()
                self.stdout.write(f"  {account.account_number}: {balance}")
        finally:
            for communicator in clients.values():
                await communicator.disconnect()

    async def part(self, title, clients, operation, expect_event):
        self.title(title)
        try:
            result = await database_sync_to_async(operation)()
            self.stdout.write(f"  Service returned: {self.fmt(result)}")
        except (services.BankingError, DemoRollback) as error:
            self.stdout.write(f"  Service raised {type(error).__name__}: {error}")

        event_ids = set()
        for name, communicator in clients.items():
            if expect_event:
                event = await communicator.receive_json_from(timeout=5)
                event_ids.add(event["event_id"])
                self.stdout.write(f"  {name} received: {json.dumps(event)}")
            extra = not await communicator.receive_nothing(timeout=QUIET_SECONDS)
            if not expect_event:
                self.stdout.write(f"  {name} received a notification: {extra}")
            elif extra:
                self.stdout.write(self.style.ERROR(f"  {name} received an UNEXPECTED extra message"))
        if expect_event:
            self.stdout.write(f"  Both clients got the same single event: {len(event_ids) == 1}")

    def rolled_back_transfer(self, from_id, to_id):
        with transaction.atomic():
            services.transfer(from_id, to_id, Decimal("50.00"))
            raise DemoRollback("the caller failed after the transfer, so everything was rolled back")

    async def connect(self, user):
        session_key = await database_sync_to_async(self.create_session)(user)
        headers = HEADERS + [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode())]
        communicator = WebsocketCommunicator(self.asgi_application(), PATH, headers=headers)
        connected, code = await communicator.connect()
        return communicator, connected, code

    @staticmethod
    def asgi_application():
        from bankpractice.asgi import application
        return application

    # --- temporary data ------------------------------------------------

    def create_accounts(self):
        accounts = [
            Account.objects.create(account_number=f"{DEMO_PREFIX}{self.run_id}-{label}", name=f"Notify demo {label}",
                                   balance=balance)
            for label, balance in (("A", Decimal("1000.00")), ("B", Decimal("500.00")))
        ]
        self.account_ids += [account.pk for account in accounts]
        return accounts

    def create_users(self):
        User = get_user_model()
        users = [
            User.objects.create_user(f"{DEMO_PREFIX}{self.run_id}-staff1".lower(), password=None, is_staff=True),
            User.objects.create_user(f"{DEMO_PREFIX}{self.run_id}-staff2".lower(), password=None, is_staff=True),
            User.objects.create_user(f"{DEMO_PREFIX}{self.run_id}-customer".lower(), password=None, is_staff=False),
        ]
        self.user_ids += [user.pk for user in users]
        return users

    def create_session(self, user):
        """A logged-in session made directly in the session store (no login view, no last_login update)."""
        session = SessionStore()
        session[SESSION_KEY] = str(user.pk)
        session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        session[HASH_SESSION_KEY] = user.get_session_auth_hash()
        session.create()
        self.session_keys.append(session.session_key)
        return session.session_key

    def new_key(self, label):
        key = f"{DEMO_PREFIX}{self.run_id}-{label}"
        self.keys.append(key)
        return key

    def delete_this_runs_data(self):
        deleted = {
            "transactions": Transaction.objects.filter(account_id__in=self.account_ids).delete()[0],
            "idempotency_records": IdempotencyRecord.objects.filter(key__in=self.keys).delete()[0],
            "accounts": Account.objects.filter(pk__in=self.account_ids).delete()[0],
            "sessions": Session.objects.filter(session_key__in=self.session_keys).delete()[0],
            "users": get_user_model().objects.filter(pk__in=self.user_ids).delete()[0],
        }
        return deleted

    def snapshot(self):
        User = get_user_model()
        return {
            "ACC001 / ACC002": list(Account.objects.filter(account_number__in=["ACC001", "ACC002"])
                                    .order_by("account_number").values_list("account_number", "balance")),
            "Other transaction records": list(Transaction.objects.exclude(account_id__in=self.account_ids)
                                              .values_list("pk", flat=True)),
            "Other idempotency records": list(IdempotencyRecord.objects.exclude(key__in=self.keys)
                                              .values_list("pk", flat=True)),
            "Other users (incl. superuser, last_login)": list(User.objects.exclude(pk__in=self.user_ids).order_by("pk")
                                                              .values_list("pk", "username", "is_staff", "is_superuser", "last_login", "password")),
            "Other sessions": list(Session.objects.exclude(session_key__in=self.session_keys)
                                   .values_list("session_key", flat=True)),
        }

    # --- output helpers ------------------------------------------------

    def fmt(self, result):
        if isinstance(result, tuple):
            return " / ".join(str(value) for value in result)
        return str(result)

    def title(self, text):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(text))
