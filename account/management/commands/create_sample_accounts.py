from decimal import Decimal

from django.core.management.base import BaseCommand

from account.models import Account

SAMPLE_ACCOUNTS = [
    ("ACC001", "Raj Kumar Ghalan", Decimal("10000.00")),
    ("ACC002", "Test User", Decimal("5000.00")),
]


class Command(BaseCommand):
    help = "Create the two classroom sample accounts if they do not already exist."

    def handle(self, *args, **options):
        for account_number, name, balance in SAMPLE_ACCOUNTS:
            account, created = Account.objects.get_or_create(
                account_number=account_number,
                defaults={"name": name, "balance": balance},
            )
            status = "Created" if created else "Already exists"
            self.stdout.write(f"{status}: {account}")
