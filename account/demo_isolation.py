"""
Keep classroom demo notifications out of the normal banking feed (Step 13).

The banking services publish real-time events after every successful commit.
The older demos (atomic_demo, race_demo, idempotency_demo, f_expression_demo)
call those real services, so without isolation their events would pop up in
the live staff feed (for example in Postman) while a demo runs.

@isolated_demo_notifications("race_demo") on a command's handle() runs the
whole demo with its OWN Redis key prefix (bankpractice:demo:<name>:<run>):
  - the services behave exactly as normal (events are still built and sent),
  - but they go to a private copy of the group that no live socket listens to,
  - afterwards only the keys under that prefix are deleted (never FLUSHDB).
"""

import functools
import uuid

from django.test.utils import override_settings

from bankpractice.test_runner import delete_keys_with_prefix, isolated_channel_layers

DEMO_PREFIX_ROOT = "bankpractice:demo"


def demo_prefix(demo_name):
    return f"{DEMO_PREFIX_ROOT}:{demo_name}:{uuid.uuid4().hex[:8]}"


def isolated_demo_notifications(demo_name):
    def decorator(handle):
        @functools.wraps(handle)
        def wrapper(self, *args, **options):
            prefix = demo_prefix(demo_name)
            try:
                with override_settings(CHANNEL_LAYERS=isolated_channel_layers(prefix)):
                    return handle(self, *args, **options)
            finally:
                removed = delete_keys_with_prefix(prefix)
                self.stdout.write(
                    f"Notifications isolated under {prefix} (not sent to the live feed); "
                    f"Redis keys removed: {removed}"
                )
        return wrapper
    return decorator
