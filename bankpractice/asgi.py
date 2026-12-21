"""
ASGI config for bankpractice project.

ASGI lets one server handle two kinds of connections on the same port:

    ProtocolTypeRouter
    |-- "http"      -> Django as usual (admin, normal views)
    |-- "websocket" -> AllowedHostsOriginValidator   rejects foreign Origin headers
                       -> AuthMiddlewareStack         reads the Django session cookie
                                                       and puts the user in scope["user"]
                          -> URLRouter                 picks the consumer by path
                             -> /ws/notifications/  -> NotificationConsumer

For more information on this file, see
https://docs.djangoproject.com/en/6.1/howto/deployment/asgi/
https://channels.readthedocs.io/
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'bankpractice.settings')

# Initialise Django BEFORE importing anything that uses models (consumers).
django_asgi_app = get_asgi_application()

from channels.auth import AuthMiddlewareStack  # noqa: E402
from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

from account.routing import websocket_urlpatterns  # noqa: E402

application = ProtocolTypeRouter({
    'http': django_asgi_app,
    'websocket': AllowedHostsOriginValidator(
        AuthMiddlewareStack(
            URLRouter(websocket_urlpatterns)
        )
    ),
})
