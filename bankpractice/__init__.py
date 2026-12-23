# Load the Celery app whenever Django starts, so tasks sent from views use this project's settings
# (Step 14F.2). Celery itself only connects to Redis when a task is sent or a worker starts.
from .celery import app as celery_app

__all__ = ("celery_app",)
