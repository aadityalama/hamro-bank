"""
Database side of the Single Room Chat (chat practical, Step 2).

Synchronous functions; the async ChatConsumer calls them through
database_sync_to_async, the history API calls them directly.

Order of events for one chat message
------------------------------------
    1. ChatConsumer validates the frame and the text            (nothing saved yet)
    2. save_authorized_message():
         re-check the session + staff access   -> None if no longer allowed (nothing saved)
         INSERT inside transaction.atomic()    -> COMMIT when the block exits
    3. only after the commit: the consumer broadcasts serialize(record) through Redis

The broadcast uses the values PostgreSQL stored (message_id, created_at), so the
WebSocket message and the history API always show the same ID and timestamp.
"""

from django.db import transaction

from .consumers import authorized_session_user
from .models import ChatMessage

DEFAULT_HISTORY_LIMIT = 50
MAX_HISTORY_LIMIT = 100


def serialize(record):
    """The public JSON shape of a chat message (same for WebSocket and history API)."""
    return {
        "type": "chat.message",
        "message_id": str(record.message_id),
        "sender": record.sender_username,       # snapshot taken at send time
        "message": record.content,
        "timestamp": record.created_at.isoformat(),  # set by PostgreSQL, UTC
    }


def save_authorized_message(session_key, user_id, text):
    """
    Re-check authorization and save the message. Returns the committed
    ChatMessage, or None if the sender is no longer allowed (nothing is saved).
    Database errors propagate to the caller (and nothing is broadcast).
    """
    user = authorized_session_user(session_key, user_id)
    if user is None:
        return None
    with transaction.atomic():
        record = ChatMessage.objects.create(sender=user, sender_username=user.get_username(), content=text)
    # The atomic block has exited: the row is COMMITTED here (autocommit mode).
    # created_at was filled in by PostgreSQL and returned by INSERT ... RETURNING.
    return record


def history_page(limit=DEFAULT_HISTORY_LIMIT, before=None):
    """
    One page of history: the `limit` newest messages older than `before`
    (a ChatMessage, or None for the newest page). Returned oldest-first for display.
    Returns (messages, has_more).
    """
    queryset = ChatMessage.objects.order_by("-created_at", "-id")
    if before is not None:
        queryset = queryset.filter(created_at__lt=before.created_at) | queryset.filter(
            created_at=before.created_at, id__lt=before.id)
        queryset = queryset.order_by("-created_at", "-id")
    rows = list(queryset[:limit + 1])
    has_more = len(rows) > limit
    page = rows[:limit]
    page.reverse()  # chronological display order
    return page, has_more
