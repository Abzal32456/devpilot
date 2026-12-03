"""Celery app. Worker: `celery -A app.tasks worker`; scheduler: `celery -A app.tasks beat`.

The beat process only PUBLISHES schedule messages to Redis, so it needs no Docker access and is not
attached to the docker-proxy network; the periodic tasks themselves run in the worker.
"""

from celery import Celery

from app.core.config import get_settings
from app.services.sandbox import SCAN_TASK_SOFT_TIME_LIMIT_S, SCAN_TASK_TIME_LIMIT_S  # noqa: F401

SANDBOX_HEALTH_KEY = "devpilot:sandbox:health"
SANDBOX_HEALTH_TTL_S = 90
HEALTH_EVERY_S = 30
REAP_EVERY_S = 600

celery_app = Celery("devpilot", include=["app.tasks.sandbox_tasks", "app.tasks.scan_tasks"])
celery_app.conf.update(
    broker_url=get_settings().redis_url,
    broker_connection_retry_on_startup=True,
    # the API publishes from a request: a dead broker must fail fast (-> 503), not hang
    broker_connection_timeout=2,
    broker_transport_options={"socket_connect_timeout": 2, "socket_timeout": 5, "max_retries": 1},
    broker_connection_max_retries=1,
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    timezone="UTC",
    beat_schedule={
        "publish-sandbox-health": {
            "task": "devpilot.publish_sandbox_health",
            "schedule": HEALTH_EVERY_S,
            "options": {"expires": HEALTH_EVERY_S},
        },
        "reap-sandbox": {
            "task": "devpilot.reap_sandbox",
            "schedule": REAP_EVERY_S,
            "options": {"expires": REAP_EVERY_S},
        },
    },
)
celery = celery_app  # `celery -A app.tasks` finds either name
