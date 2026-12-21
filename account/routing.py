"""WebSocket URL routes (the WebSocket version of urls.py)."""

from django.urls import path

from .chat_consumers import ChatConsumer
from .consumers import NotificationConsumer

websocket_urlpatterns = [
    path('ws/notifications/', NotificationConsumer.as_asgi()),
    # Single Room Chat practical: separate consumer and Redis group (single_room_chat).
    path('ws/chat/', ChatConsumer.as_asgi()),
]
