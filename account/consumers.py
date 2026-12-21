"""
WebSocket consumers (Step 11).

A consumer is the WebSocket version of a Django view: instead of one request
and one response, it handles a long-lived connection with three events:

    connect()     the client wants to open the connection
    receive()     the client sent a message
    disconnect()  the connection closed

Connection rules for this classroom lab:
  - The Origin must be allowed (checked earlier by AllowedHostsOriginValidator).
  - The user must be logged in with a normal Django session (AuthMiddlewareStack
    reads the "sessionid" cookie) and must be an ACTIVE STAFF user.
Anyone else is rejected during the handshake, before the connection opens.

Banking events (Step 12): services publish banking.*.success events to the
group after COMMIT (see notifications.py). Before forwarding each one, this
consumer re-checks in the database that the session still exists and the user
is still an active staff member. If not, the socket is closed instead.
Note: this check runs when an event arrives - logging out does not close an
idle socket by itself.
"""

import json
from importlib import import_module

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.utils.crypto import constant_time_compare

# Every accepted connection joins this group; notifications.py broadcasts to it.
from .notifications import NOTIFICATIONS_GROUP

# Close codes 4000-4999 are free for applications to use.
CLOSE_NOT_ALLOWED = 4003

MAX_MESSAGE_LENGTH = 1024  # characters; this lab only expects tiny messages


def is_allowed_user(user):
    return bool(user and user.is_authenticated and user.is_active and user.is_staff)


def authorized_session_user(session_key, user_id):
    """
    Re-check a connection's authorization in the database (synchronous).

    Returns the CURRENT user if the original session still exists, still belongs
    to the same user, the user is still active staff, and the password has not
    changed since login. Otherwise returns None. Shared by the banking
    notification consumer and the chat consumer.
    """
    if not session_key:
        return None
    store = import_module(settings.SESSION_ENGINE).SessionStore(session_key=session_key)
    data = store.load()  # {} if the session was deleted (logout) or has expired
    if str(data.get(SESSION_KEY)) != str(user_id):
        return None
    user = get_user_model().objects.filter(pk=user_id).first()
    if not is_allowed_user(user):  # deleted, deactivated or no longer staff
        return None
    # A password change invalidates old sessions in Django; honour that here too.
    session_hash = data.get(HASH_SESSION_KEY)
    if not session_hash or not constant_time_compare(session_hash, user.get_session_auth_hash()):
        return None
    return user


class NotificationConsumer(AsyncJsonWebsocketConsumer):

    async def connect(self):
        user = self.scope.get("user")
        if not is_allowed_user(user):
            # Closing BEFORE accept() rejects the handshake (the client sees HTTP 403).
            await self.close(code=CLOSE_NOT_ALLOWED)
            return

        # Remember who connected and with which session, to re-check them later.
        self.user_id = user.pk
        self.session_key = getattr(self.scope.get("session"), "session_key", None)

        await self.channel_layer.group_add(NOTIFICATIONS_GROUP, self.channel_name)
        self.joined_group = True
        await self.accept()
        await self.send_json({
            "type": "connection.established",
            "message": "WebSocket connection established",
        })

    async def receive(self, text_data=None, bytes_data=None, **kwargs):
        """Check the raw message ourselves so bad input gets a clear error, not a crash."""
        if text_data is None:
            await self.send_error("Only text (JSON) messages are supported.")
            return
        if len(text_data) > MAX_MESSAGE_LENGTH:
            await self.send_error(f"Message too long (max {MAX_MESSAGE_LENGTH} characters).")
            return
        try:
            content = json.loads(text_data)
        except ValueError:
            await self.send_error("Message is not valid JSON.")
            return
        if not isinstance(content, dict):
            await self.send_error('Message must be a JSON object, for example {"type": "ping"}.')
            return

        await self.receive_json(content)

    async def receive_json(self, content, **kwargs):
        if content.get("type") == "ping":
            await self.send_json({"type": "pong"})
        else:
            await self.send_error('Unknown message type. Supported: "ping".')

    async def lab_test_event(self, event):
        """
        Classroom test event (Step 11B), NOT a banking notification.

        Anything in this process or another process can broadcast it with:
            channel_layer.group_send("banking_notifications",
                                     {"type": "lab.test_event", "message": "hello"})
        Channels turns "lab.test_event" into a call to this method on every
        connected consumer in the group. With the Redis channel layer the
        sender can be a completely different process.
        """
        await self.send_json({"type": "lab.test_event", "message": str(event.get("message", ""))})

    async def banking_event(self, event):
        """
        A banking.*.success event from notifications.send_event() (any process).
        Re-check authorization first; deliver only to users who are still allowed.
        """
        if not await self.still_authorized():
            await self.leave_group()  # stop receiving events at once
            await self.close(code=CLOSE_NOT_ALLOWED)
            return
        await self.send_json(event["event"])

    @database_sync_to_async
    def still_authorized(self):
        """Is the original session still valid, and is its user still active staff?"""
        return authorized_session_user(self.session_key, self.user_id) is not None

    async def disconnect(self, code):
        await self.leave_group()

    async def leave_group(self):
        # Only connections that were accepted joined the group; leave it only once.
        if getattr(self, "joined_group", False):
            self.joined_group = False
            await self.channel_layer.group_discard(NOTIFICATIONS_GROUP, self.channel_name)

    async def send_error(self, message):
        await self.send_json({"type": "error", "message": message})
