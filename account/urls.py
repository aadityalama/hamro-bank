from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic import RedirectView

from . import chat_views, views

app_name = "bank"

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="bank:overview", permanent=False)),
    path("login/", views.StaffLoginView.as_view(), name="login"),
    # Django's LogoutView only accepts POST (a link cannot log you out by accident).
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("dashboard/", views.overview, name="overview"),
    path("dashboard/profile/", views.profile, name="profile"),
    # Step 14C: accounts and money operations (money moves only through account/services.py)
    path("dashboard/accounts/", views.accounts, name="accounts"),
    path("dashboard/accounts/<int:pk>/", views.account_detail, name="account_detail"),
    path("dashboard/deposit/", views.deposit, name="deposit"),
    path("dashboard/withdrawal/", views.withdrawal, name="withdrawal"),
    path("dashboard/transfer/", views.transfer, name="transfer"),
    # Step 14D: read-only transaction history
    path("dashboard/transactions/", views.transactions, name="transactions"),
    path("dashboard/transactions/<int:pk>/", views.transaction_detail, name="transaction_detail"),
    # Step 14E: live notifications (session feed) and the read-only live refresh API
    path("dashboard/notifications/", views.notifications, name="notifications"),
    path("api/dashboard/live/", views.live_snapshot, name="live_snapshot"),
    path("dashboard/labs/", views.upcoming_view("labs"), name="labs"),
    # Step 14F.1: Redis Caching & Performance Lab (staff only, isolated data)
    path("dashboard/labs/cache/", views.cache_lab_view, name="cache_lab"),
    # Step 14F.2: Celery Background Tasks & Scheduling Lab (active superusers only, synthetic tasks)
    path("dashboard/labs/celery/", views.celery_lab_view, name="celery_lab"),
    path("dashboard/labs/celery/status/", views.celery_lab_status, name="celery_lab_status"),
    path("dashboard/labs/celery/receipts/<str:task_id>/", views.celery_lab_receipt, name="celery_lab_receipt"),
    # Single Room Chat history (staff-only JSON API)
    path("api/chat/history/", chat_views.chat_history, name="chat_history"),
    path("chat/", views.chat, name="chat"),
]
