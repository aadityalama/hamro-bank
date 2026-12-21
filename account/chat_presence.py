"""
Staff presence for the Single Room Chat (chat practical, Step 4).

How "online" is decided
-----------------------
Every open /ws/chat/ connection has its own entry in one Redis sorted set:

    <channel-layer prefix>:presence:connections     member  "<user_id>:<channel_name>"
                                                    score   expiry time (unix seconds)

- connect     -> add the entry (expires in PRESENCE_TTL_SECONDS)
- heartbeat   -> every HEARTBEAT_SECONDS the consumer refreshes its own entry (server side,
                 so a Postman connection counts too and no client cooperation is needed)
- disconnect  -> remove the entry immediately

A staff member is ONLINE while at least one of their entries has not expired, so two
browser tabs count once, and closing one tab keeps them online. If a server process dies
without running disconnect (crash, restart, auto-reload), its entries simply expire and
are swept away by the next heartbeat or connection of anyone else: automatic cleanup.

Every change runs as one Redis MULTI/EXEC transaction that also increments a version
number. Clients use that number to ignore presence snapshots that arrive out of order.

Keys live under the channel layer's prefix, so the test runner's isolated prefix covers
them and its prefix-only cleanup deletes them. Nothing here ever flushes Redis.
With the in-memory channel layer (single process, no Redis) an in-process store is used.
"""

import asyncio
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models.functions import Lower

PRESENCE_TTL_SECONDS = 60     # an entry not refreshed for this long is considered gone
HEARTBEAT_SECONDS = 20        # how often each connection refreshes its entry
VERSION_TTL_SECONDS = 7 * 24 * 3600
REDIS_BACKEND = "channels_redis.core.RedisChannelLayer"


def member_key(user_id, channel_name):
    return f"{user_id}:{channel_name}"


def user_ids(members):
    """{"7:specific.abc!x", ...} -> {7, ...}"""
    ids = set()
    for member in members:
        text = member.decode() if isinstance(member, bytes) else member
        head = text.split(":", 1)[0]
        if head.isdigit():
            ids.add(int(head))
    return ids


class RedisPresenceStore:

    def __init__(self, url, prefix):
        self.url = url
        self.key = f"{prefix}:presence:connections"
        self.version_key = f"{prefix}:presence:version"

    async def change(self, add=None, remove=None, ttl=None):
        """Apply one change atomically. Returns (online user ids before, after, version)."""
        import redis.asyncio as aioredis

        ttl = PRESENCE_TTL_SECONDS if ttl is None else ttl
        now = time.time()
        client = aioredis.from_url(self.url, socket_timeout=5)
        try:
            pipe = client.pipeline(transaction=True)
            pipe.zrange(self.key, 0, -1)                       # before (still includes expired entries)
            pipe.zremrangebyscore(self.key, "-inf", now)       # sweep expired entries
            if add:
                pipe.zadd(self.key, {add: now + ttl})
            if remove:
                pipe.zrem(self.key, remove)
            pipe.zrange(self.key, 0, -1)                       # after
            pipe.expire(self.key, max(int(ttl * 2), 1))        # the whole set vanishes if nobody refreshes it
            pipe.incr(self.version_key)
            pipe.expire(self.version_key, VERSION_TTL_SECONDS)
            results = await pipe.execute()
        finally:
            await client.aclose()
        before, after, version = results[0], results[-4], results[-2]
        return user_ids(before), user_ids(after), int(version)


class MemoryPresenceStore:
    """Same behaviour in one process (used only with the in-memory channel layer)."""

    def __init__(self):
        self.entries = {}
        self.version = 0
        self.lock = asyncio.Lock()

    async def change(self, add=None, remove=None, ttl=None):
        ttl = PRESENCE_TTL_SECONDS if ttl is None else ttl
        async with self.lock:
            now = time.time()
            before = user_ids(self.entries)
            self.entries = {m: exp for m, exp in self.entries.items() if exp > now}
            if add:
                self.entries[add] = now + ttl
            if remove:
                self.entries.pop(remove, None)
            self.version += 1
            return before, user_ids(self.entries), self.version


_memory_store = MemoryPresenceStore()


def get_store():
    layer = settings.CHANNEL_LAYERS["default"]
    if layer["BACKEND"] == REDIS_BACKEND:
        return RedisPresenceStore(settings.REDIS_URL, layer.get("CONFIG", {}).get("prefix", "asgi"))
    return _memory_store


def presence_state(online_ids, version):
    """The snapshot sent to clients: every active staff member and whether they are online.

    Only usernames and display names are shared (no ids, emails or connection details).
    Online ids that are no longer active staff are ignored.
    """
    staff = (get_user_model().objects.filter(is_active=True, is_staff=True)
             .order_by(Lower("username")).values("id", "username", "first_name", "last_name"))
    members = [{
        "username": row["username"],
        "name": f"{row['first_name']} {row['last_name']}".strip(),
        "online": row["id"] in online_ids,
    } for row in staff]
    return {
        "type": "presence.state",
        "version": version,
        "online_count": sum(1 for m in members if m["online"]),
        "members": members,
    }
