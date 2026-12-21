"""
Chat history API (chat practical, Step 2).

    GET /api/chat/history/                      newest 50 messages, oldest-first
    GET /api/chat/history/?limit=20             newest 20 (1-100)
    GET /api/chat/history/?before=<message_id>&limit=20
                                                 the 20 messages just OLDER than that message

Pagination is cursor-based: "next_before" in a response is the message_id of the
oldest message on the page; pass it as ?before= to get the next older page.
A cursor is only a public message_id; it grants nothing by itself (staff access
is still required) and unknown or malformed cursors are rejected.

Access: authenticated, active staff only (same rule as the WebSocket consumers).
  - not logged in   -> 401 JSON (no redirect: this is an API)
  - not staff       -> 403 JSON
Responses are never cached (Cache-Control: no-store via never_cache).
"""

import uuid

from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import chat_store
from .consumers import is_allowed_user
from .models import ChatMessage

ALLOWED_PARAMETERS = {"limit", "before"}


def error(status, message):
    return JsonResponse({"error": message}, status=status)


def parse_limit(raw):
    if raw is None:
        return chat_store.DEFAULT_HISTORY_LIMIT
    if not raw.isdigit():  # rejects "", "-5", "1.5", "abc", " 5"
        raise ValueError(f"limit must be a whole number from 1 to {chat_store.MAX_HISTORY_LIMIT}.")
    limit = int(raw)
    if not 1 <= limit <= chat_store.MAX_HISTORY_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {chat_store.MAX_HISTORY_LIMIT}.")
    return limit


def parse_before(raw):
    if raw is None:
        return None
    try:
        message_id = uuid.UUID(raw)
    except ValueError:
        raise ValueError("before must be a message_id from a previous response.")
    anchor = ChatMessage.objects.filter(message_id=message_id).only("id", "created_at").first()
    if anchor is None:
        raise ValueError("before does not match any chat message.")
    return anchor


@never_cache
@require_GET
def chat_history(request):
    if not request.user.is_authenticated:
        return error(401, "Authentication required.")
    if not is_allowed_user(request.user):
        return error(403, "Staff access only.")

    unknown = sorted(set(request.GET) - ALLOWED_PARAMETERS)
    if unknown:
        return error(400, f"Unknown parameter(s): {', '.join(unknown)}. Allowed: limit, before.")
    if any(len(request.GET.getlist(name)) > 1 for name in request.GET):
        return error(400, "Each parameter may be given only once.")
    try:
        limit = parse_limit(request.GET.get("limit"))
        before = parse_before(request.GET.get("before"))
    except ValueError as problem:
        return error(400, str(problem))

    page, has_more = chat_store.history_page(limit=limit, before=before)
    messages = [chat_store.serialize(record) for record in page]
    return JsonResponse({
        "messages": messages,
        "count": len(messages),
        "limit": limit,
        "has_more": has_more,
        "next_before": messages[0]["message_id"] if has_more and messages else None,
    })
