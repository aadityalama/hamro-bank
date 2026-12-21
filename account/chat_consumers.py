"""
Single Room Chat (classroom practical, Step 1: backend + WebSocket).

    ws://127.0.0.1:8001/ws/chat/   ->  ChatConsumer  ->  Redis group "single_room_chat"

How a message travels
---------------------
    client A  --{"type": "chat.message", "message": "Hi"}-->  ChatConsumer(A).receive()
        1. validate the frame and the JSON (size, type, fields, text)
        2. re-check A's session + staff access in the database
        3. build the message ON THE SERVER: message_id (uuid4), sender (from the
           database user, never from the client), UTC timestamp
        4. group_send("single_room_chat", {"type": "chat.broadcast", ...})   (via Redis)
    every ChatConsumer in the group (A, B, C ... in any Daphne process)
        5. chat_broadcast(): re-check THAT recipient's session + staff access
        6. send the JSON to its WebSocket (or close with 4003 if no longer allowed)

Security rules
--------------
- Same handshake rules as the banking feed: allowed Origin (AllowedHostsOriginValidator),
  Django session cookie, active staff user. Everyone else is rejected (403).
- Clients can only send "ping", "chat.message" and (Step 4) "presence.subscribe",
  "typing.start" and "typing.stop". Any other type - including
  server event names such as "chat.broadcast" or "banking.event" - is rejected,
  so a client cannot forge server events. Channel-layer handlers are only
  reachable from the server side (group_send), never from WebSocket frames.
- A chat.message may contain ONLY "type" and "message". Extra fields such as
  "sender" or "message_id" are rejected (no impersonation).
- Message text is plain text: it is delivered exactly as validated, never
  interpreted as HTML here. Clients must render it as text (textContent).
- Step 2: every valid message is saved in PostgreSQL (ChatMessage) BEFORE it is
  broadcast; the broadcast happens only after the commit and carries the stored
  message_id and timestamp. Invalid or unauthorized messages are never saved.
  History is fetched over HTTP (/api/chat/history/), never pushed on connect.

This group is completely separate from the banking notification group
("banking_notifications"): different endpoint, consumer and group name.

Step 4: presence and typing (see chat_presence.py)
--------------------------------------------------
- Every open connection is registered in the presence store on connect, refreshed by a
  server-side heartbeat, and removed on disconnect (or expires if the process dies).
  The heartbeat also re-checks the session, so a revoked user is closed (4003) and goes
  offline within HEARTBEAT_SECONDS even if nobody sends a message.
- Presence and typing events are OPT-IN: a connection receives them only after it sends
  {"type": "presence.subscribe"}. Clients that never subscribe (for example the Postman
  practical) see exactly the Step 1-3 protocol.
- {"type": "typing.start"} / {"type": "typing.stop"} (no other fields) are relayed to the
  OTHER subscribed connections as {"type": "typing", "username": ..., "typing": true|false}.
  The username always comes from the server. Repeated typing.start frames are throttled.

Notification sounds: notify-only connections (/ws/chat/?mode=notify)
--------------------------------------------------------------------
Dashboard pages other than /chat/ open a RECEIVE-ONLY connection so they can play a sound
for new chat messages. Such a connection gets the same chat.message broadcasts (with the
same recipient re-check), but it is NOT registered in presence ("online" still means
"has Staff Chat open"), it cannot send messages, typing or presence frames (only ping), and
its connection.established carries "mode": "notify".
"""

import asyncio
import json
import logging
import time
import unicodedata
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from . import chat_presence, chat_store
from .consumers import CLOSE_NOT_ALLOWED, authorized_session_user, is_allowed_user

logger = logging.getLogger(__name__)

CHAT_GROUP = "single_room_chat"
MAX_FRAME_LENGTH = 4096      # characters in one raw incoming frame
MAX_CHAT_LENGTH = 1000       # characters of message text (after trimming)
ALLOWED_CONTROL_CHARACTERS = {"\n", "\t"}
TYPING_THROTTLE_SECONDS = 2.5  # a repeated typing.start within this time is not relayed again
SUPPORTED_TYPES = '"chat.message", "ping", "presence.subscribe", "typing.start", "typing.stop"'


class ChatValidationError(Exception):
    """A client message that is rejected with an error reply (the socket stays open)."""


def clean_chat_text(value):
    """Validate the text of a chat message and return it trimmed. Raises ChatValidationError."""
    if not isinstance(value, str):
        raise ChatValidationError('"message" must be a text string.')
    text = value.strip()
    if not text:
        raise ChatValidationError("Message cannot be empty.")
    if len(text) > MAX_CHAT_LENGTH:
        raise ChatValidationError(f"Message too long (max {MAX_CHAT_LENGTH} characters).")
    if any(unicodedata.category(ch) == "Cc" and ch not in ALLOWED_CONTROL_CHARACTERS for ch in text):
        raise ChatValidationError("Message contains unsupported control characters.")
    return text


class ChatConsumer(AsyncJsonWebsocketConsumer):

    async def connect(self):
        user = self.scope.get("user")
        if not is_allowed_user(user):
            await self.close(code=CLOSE_NOT_ALLOWED)  # before accept() -> handshake rejected (403)
            return
        self.user_id = user.pk
        self.username = user.get_username()
        self.session_key = getattr(self.scope.get("session"), "session_key", None)
        self.presence_member = chat_presence.member_key(self.user_id, self.channel_name)
        self.presence_joined = False
        self.subscribed = False
        self.presence_version = -1   # newest snapshot version sent to this connection
        self.typing = False
        self.typing_sent_at = 0.0
        self.heartbeat_task = None
        query = parse_qs(self.scope.get("query_string", b"").decode("latin-1"))
        self.notify_only = query.get("mode") == ["notify"]

        await self.channel_layer.group_add(CHAT_GROUP, self.channel_name)
        self.joined_group = True
        await self.accept()
        welcome = {
            "type": "connection.established",
            "room": CHAT_GROUP,
            "username": user.get_username(),
            "message": "Connected to the single room chat",
        }
        if self.notify_only:
            welcome["mode"] = "notify"
            await self.send_json(welcome)
            return  # receive-only: not counted as online, no heartbeat
        await self.send_json(welcome)
        self.presence_joined = True
        await self.presence_change(add=self.presence_member)
        self.heartbeat_task = asyncio.create_task(self.heartbeat_loop())

    # --- messages from the client -------------------------------------

    async def receive(self, text_data=None, bytes_data=None, **kwargs):
        if text_data is None:
            await self.send_error("Only text (JSON) messages are supported.")
            return
        if len(text_data) > MAX_FRAME_LENGTH:
            await self.send_error(f"Frame too large (max {MAX_FRAME_LENGTH} characters).")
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
        message_type = content.get("type")
        if message_type == "ping":
            await self.send_json({"type": "pong"})
        elif self.notify_only:
            await self.send_error('This connection only receives notifications (mode=notify). Supported: "ping".')
        elif message_type == "chat.message":
            await self.handle_chat_message(content)
        elif message_type in ("presence.subscribe", "typing.start", "typing.stop"):
            extra_fields = sorted(set(content) - {"type"})
            if extra_fields:
                await self.send_error(f"Unexpected field(s): {', '.join(extra_fields)}. Send only \"type\".")
            elif message_type == "presence.subscribe":
                await self.subscribe_presence()
            else:
                await self.set_typing(message_type == "typing.start")
        else:
            await self.send_error(f"Unsupported message type. Supported: {SUPPORTED_TYPES}.")

    async def handle_chat_message(self, content):
        extra_fields = sorted(set(content) - {"type", "message"})
        if extra_fields:
            await self.send_error(
                f"Unexpected field(s): {', '.join(extra_fields)}. "
                'Send only "type" and "message"; the server sets the sender, ID and time.'
            )
            return
        try:
            text = clean_chat_text(content.get("message"))
        except ChatValidationError as error:
            await self.send_error(str(error))
            return

        # Step 2: re-check authorization AND save, in one database call.
        try:
            record = await database_sync_to_async(chat_store.save_authorized_message)(
                self.session_key, self.user_id, text)
        except Exception as error:
            # Nothing was committed, so nothing is broadcast.
            logger.warning("Chat message not saved (user_id=%s): %s", self.user_id, type(error).__name__)
            await self.send_error("Message could not be saved. It was not sent; please try again.")
            return
        if record is None:  # sender no longer allowed: nothing saved
            await self.reject_and_close()
            return

        # Sending a message ends "typing" (clients clear the indicator when the message arrives).
        self.typing = False
        # The row is committed. Broadcast exactly what PostgreSQL stored.
        payload = chat_store.serialize(record)
        try:
            await self.channel_layer.group_send(CHAT_GROUP, {"type": "chat.broadcast", "payload": payload})
        except Exception as error:
            # The message IS saved (it will appear in the history); only live delivery failed.
            logger.warning("Chat broadcast failed (message_id=%s): %s", payload["message_id"], type(error).__name__)
            await self.send_json({
                "type": "error",
                "message": "Message saved, but live delivery failed. It is available in the chat history.",
                "message_id": payload["message_id"],
            })

    # --- messages from the channel layer (server side only) -----------

    async def chat_broadcast(self, event):
        """Deliver a chat message to this member, if it is still allowed (re-check BEFORE delivering)."""
        if await self.current_user() is None:
            await self.reject_and_close()
            return
        await self.send_json(event["payload"])

    async def chat_presence(self, event):
        """A presence snapshot, for subscribed connections only, and only if newer than what it has."""
        payload = event["payload"]
        if self.subscribed and payload["version"] > self.presence_version:
            self.presence_version = payload["version"]
            await self.send_json(payload)

    async def chat_typing(self, event):
        """Someone else is typing (or stopped). Not echoed to the connection that sent it."""
        if self.subscribed and event.get("origin") != self.channel_name:
            await self.send_json(event["payload"])

    # --- presence and typing (Step 4) -----------------------------------

    async def subscribe_presence(self):
        self.subscribed = True
        try:
            _, online, version = await chat_presence.get_store().change()
            state = await database_sync_to_async(chat_presence.presence_state)(online, version)
        except Exception as error:
            logger.warning("Presence state unavailable: %s", type(error).__name__)
            await self.send_json({"type": "presence.unavailable",
                                  "message": "Online status is temporarily unavailable."})
            return
        self.presence_version = max(self.presence_version, state["version"])
        await self.send_json(state)

    async def presence_change(self, add=None, remove=None):
        """Update the store; if the set of online users changed, broadcast a fresh snapshot."""
        try:
            before, after, version = await chat_presence.get_store().change(add=add, remove=remove)
            if before == after:
                return
            state = await database_sync_to_async(chat_presence.presence_state)(after, version)
            await self.channel_layer.group_send(CHAT_GROUP, {"type": "chat.presence", "payload": state})
        except Exception as error:
            # Presence is best effort: chat keeps working, entries expire on their own.
            logger.warning("Presence update failed (user_id=%s): %s", self.user_id, type(error).__name__)

    async def heartbeat_loop(self):
        while True:
            await asyncio.sleep(chat_presence.HEARTBEAT_SECONDS)
            try:
                if await self.current_user() is None:   # session revoked: close and go offline now
                    await self.reject_and_close()
                    return
                await self.presence_change(add=self.presence_member)  # refresh + sweep expired entries
            except asyncio.CancelledError:
                raise
            except Exception as error:  # e.g. database briefly unavailable: try again next beat
                logger.warning("Presence heartbeat failed (user_id=%s): %s", self.user_id, type(error).__name__)

    async def set_typing(self, typing):
        now = time.monotonic()
        if typing:
            if self.typing and now - self.typing_sent_at < TYPING_THROTTLE_SECONDS:
                return
            self.typing_sent_at = now
        elif not self.typing:
            return
        self.typing = typing
        await self.broadcast_typing(typing)

    async def broadcast_typing(self, typing):
        try:
            await self.channel_layer.group_send(CHAT_GROUP, {
                "type": "chat.typing", "origin": self.channel_name,
                "payload": {"type": "typing", "username": self.username, "typing": typing},
            })
        except Exception as error:
            logger.warning("Typing relay failed (user_id=%s): %s", self.user_id, type(error).__name__)

    async def leave_presence(self):
        task, self.heartbeat_task = getattr(self, "heartbeat_task", None), None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        if getattr(self, "typing", False):
            self.typing = False
            await self.broadcast_typing(False)
        if getattr(self, "presence_joined", False):
            self.presence_joined = False
            await self.presence_change(remove=self.presence_member)

    # --- helpers --------------------------------------------------------

    @database_sync_to_async
    def current_user(self):
        return authorized_session_user(self.session_key, self.user_id)

    async def reject_and_close(self):
        await self.leave_presence()
        await self.leave_group()
        await self.close(code=CLOSE_NOT_ALLOWED)

    async def disconnect(self, code):
        await self.leave_presence()
        await self.leave_group()

    async def leave_group(self):
        if getattr(self, "joined_group", False):
            self.joined_group = False
            await self.channel_layer.group_discard(CHAT_GROUP, self.channel_name)

    async def send_error(self, message):
        await self.send_json({"type": "error", "message": message})
