# HAMRO BANK

**Smart Banking Solutions**

A Django classroom project about keeping money correct when many things happen at once. It is a small banking dashboard for staff, built on PostgreSQL, with hands-on demos of transactions, race conditions, row locking and idempotency, plus live updates over WebSockets.

> **Educational project.** It uses sample data and runs on one computer. It is not a real bank and is not ready for real money. See [Limitations](#limitations).

## Contents

- [Features](#features)
- [Technology](#technology)
- [Project structure](#project-structure)
- [Setup](#setup)
- [How it works](#how-it-works)
- [Classroom demos](#classroom-demos)
- [Running the tests](#running-the-tests)
- [Limitations](#limitations)

## Features

### Completed

| Area | What it does |
|---|---|
| Accounts | Account list and detail pages; the database itself refuses negative balances |
| Money operations | Deposit, withdrawal and transfer, each all-or-nothing |
| Concurrency safety | PostgreSQL row locking with a fixed lock order for transfers |
| Duplicate protection | Idempotency keys, so a double-click or retry never moves money twice |
| Transaction history | Search, filters, pages and a detail view for every record |
| Live notifications | Bell, pop-up messages, session feed and balances that refresh by themselves |
| Staff chat | One shared room with saved history, online list and typing indicator |
| Notification sounds | A different short tone per event, with volume and on/off settings |
| Staff login | Dashboard for staff users only, plus Django Admin |
| Classroom demos | Terminal commands that show each concept on temporary data |

### Pending

| Area | Status |
|---|---|
| Practical Labs page | Not built yet. The menu item opens a placeholder; use the [terminal demos](#classroom-demos) instead |
| Security review | Planned: production settings, stricter login protection |
| Token (JWT) login | Not included. The project uses Django's session login |

## Technology

| Part | Used for |
|---|---|
| Python 3.14, Django 6.1 | Web application (Django 6.1 needs Python 3.12 or newer) |
| PostgreSQL 18 | Main database, needed for real row locking |
| Redis 8 | Passes live events between processes |
| Django Channels, Daphne | WebSockets and the development server |
| HTML, CSS, plain JavaScript | Dashboard, with no front-end framework |

These are the versions the project was developed with. Exact Python package versions are in `requirements.txt`.

## Project structure

```text
hamro-bank/
├── manage.py
├── requirements.txt
├── .env.example            Example settings (placeholders only)
├── bankpractice/           Project settings, URLs, ASGI setup, test runner
└── account/                The banking application
    ├── models.py           Account, Transaction, IdempotencyRecord, ChatMessage
    ├── services.py         Deposit, withdraw, transfer: the only code that moves dashboard money
    ├── operations.py       Form tokens, idempotency keys, receipts
    ├── race_lab.py         A deliberately unsafe withdrawal, for teaching
    ├── f_expression_lab.py F expression examples
    ├── notifications.py    Builds and sends live banking events
    ├── consumers.py        Banking WebSocket
    ├── chat_*.py           Staff chat: WebSocket, storage, online status, history
    ├── dashboard.py, history.py, views.py, forms.py, urls.py
    ├── management/commands/  Classroom demos
    ├── migrations/         Database structure
    ├── templates/, static/ Pages, styles and scripts
    ├── js_tests/           Browser tests for the JavaScript
    └── tests.py            Python test suite
```

## Setup

You need Python, PostgreSQL and Redis installed. The commands are for macOS or Linux.

### 1. Get the code and install packages

```bash
git clone <repository-url> hamro-bank
cd hamro-bank
python3 -m venv myenv
source myenv/bin/activate
pip install -r requirements.txt
```

### 2. Create the PostgreSQL database

Start PostgreSQL, open `psql postgres` as an administrator, and run this with your own names and password:

```sql
CREATE ROLE your_db_user WITH LOGIN PASSWORD 'your-own-password' CREATEDB;
CREATE DATABASE your_db_name OWNER your_db_user;
```

`CREATEDB` lets Django create its separate, temporary test database.

### 3. Start Redis

```bash
redis-server
```

Leave it running in its own terminal, or run it as a background service. `redis-cli ping` should answer `PONG`.

### 4. Create your settings file

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(50))"
```

Open `.env`, paste the generated text as `DJANGO_SECRET_KEY`, and fill in the database name, user and password from step 2. Git ignores `.env`; never share it.

| Setting | Meaning |
|---|---|
| `DJANGO_SECRET_KEY` | Signs sessions and forms. Required |
| `DB_ENGINE` | `postgres`, or `sqlite` for a quick look without real row locking |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | PostgreSQL connection |
| `CHANNEL_LAYER_BACKEND` | `redis`, or `memory` to run without Redis in a single process |
| `REDIS_URL`, `CHANNELS_REDIS_PREFIX` | Redis address and the prefix for this project's keys |

### 5. Create the tables, a login and sample accounts

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py create_sample_accounts
```

`create_sample_accounts` adds two sample accounts (ACC001 and ACC002) if they do not exist yet.

### 6. Start the server

```bash
python manage.py runserver 127.0.0.1:8001
```

- Dashboard: <http://127.0.0.1:8001/>
- Admin: <http://127.0.0.1:8001/admin/>

The dashboard accepts staff users only. To add another one, create the user in Admin and tick **Staff status**.

## How it works

### Transaction atomicity

A transfer has several steps: take money from one account, add it to the other, and write two history records. `transaction.atomic()` makes them one unit. If any step fails, PostgreSQL undoes all of them, so money cannot leave one account without reaching the other.

### Race conditions and row locking

Suppose an account holds 10,000 and two people withdraw 8,000 at the same moment. If both read the balance first, both think there is enough, and 16,000 is paid out. `atomic()` alone does not prevent this.

The fix is to lock the row *before* reading the balance:

```python
with transaction.atomic():
    account = Account.objects.select_for_update().get(pk=account_id)
    if account.balance < amount:
        raise InsufficientBalanceError(...)
```

The second withdrawal waits, then reads the new balance of 2,000 and is refused. Transfers lock two rows, always the lower id first, so two opposite transfers cannot block each other forever (a deadlock).

### Idempotency

Every form carries a signed, one-time token that becomes an idempotency key.

| Request | Result |
|---|---|
| First time with a key | The money moves and the result is stored |
| Same key, same request | Nothing moves; the stored result is returned |
| Same key, different details | Rejected |

A `UNIQUE` rule in the database enforces this, even for two requests at the same instant.

### F expressions

`F("balance") + amount` asks the database to do the arithmetic, instead of reading the value into Python and writing it back:

```python
Account.objects.filter(pk=account_id).update(balance=F("balance") + amount)
```

This avoids lost updates in simple changes. The dashboard uses row locking instead, because it must also check the balance and record the balance after each operation. The F expression examples are in `f_expression_lab.py`.

### WebSocket notifications

```text
Operation -> database COMMIT -> Redis -> WebSocket -> staff browsers
```

Events are sent with `transaction.on_commit()`, so failed, rolled-back and repeated requests send nothing. Account numbers in events are masked. When an event arrives, the page reads the current figures again from the database instead of calculating them itself.

Only signed-in staff can connect, and connections from other websites are refused.

### Staff chat

All staff share one room. Messages are saved in PostgreSQL before they are sent out, so history survives a restart. Online status and typing are temporary and are not stored in PostgreSQL.

### Notification sounds

The browser generates the tones, so there are no audio files. With several tabs open, each event is played once. Browsers block sound until you click or type in a page, so a freshly opened tab stays silent until then.

## Classroom demos

Each command uses its own temporary data and removes it afterwards.

| Command | Shows |
|---|---|
| `python manage.py atomic_demo` | A failed transfer being fully undone |
| `python manage.py race_demo` | The unsafe double withdrawal, then the locked version |
| `python manage.py idempotency_demo` | Retries, conflicts and a double-click |
| `python manage.py f_expression_demo` | Lost updates compared with F expressions |
| `python manage.py notification_demo` | Which operations send live events |

`race_demo`, `idempotency_demo` and `f_expression_demo` need PostgreSQL. `notification_demo` needs Redis.

`python manage.py postman_practical` helps with trying the WebSockets in Postman. It works in steps: start with `setup` and finish with `cleanup`.

## Running the tests

```bash
python manage.py check
python manage.py test --noinput
```

The suite has 354 tests. PostgreSQL and Redis must be running. Tests use a separate temporary database and their own Redis keys, so your data is not touched. The JavaScript tests need Google Chrome and are skipped if it is not installed.

## Limitations

- Built for learning on one computer: debug mode is on, and only `127.0.0.1` and `localhost` are allowed.
- No HTTPS, deployment setup, login attempt limits or two-step login.
- One currency, with no interest, fees, statements or customer logins.
- Any staff user can operate on any account, and transaction records do not store which staff user made them.
- Live notifications are best-effort and kept only in the browser tab. Transaction History is the permanent record.
- SQLite can show the pages, but it does not support the row locking this project teaches.
- `race_lab.py` contains unsafe code on purpose. Never use it as an example of how to move money.
