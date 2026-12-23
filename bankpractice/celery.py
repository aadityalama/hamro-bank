"""
Celery application for HAMRO BANK (Step 14F.2, Celery Background Tasks & Scheduling Lab).

Every Celery setting lives in bankpractice/settings.py under the CELERY_ namespace
(CELERY_BROKER_URL -> broker_url, ...), read from environment variables / .env.

Start a worker and the scheduler from the project folder (both stay on this computer):

    myenv/bin/celery -A bankpractice worker --loglevel=info --concurrency=2
    myenv/bin/celery -A bankpractice beat --loglevel=info

Only the Celery Tasks Lab (account/tasks.py, account/celery_lab.py) sends tasks. Deposits,
withdrawals, transfers and balances never go through Celery: they stay in account/services.py,
inside PostgreSQL transactions with row locks and idempotency records.
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bankpractice.settings")

app = Celery("bankpractice")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
