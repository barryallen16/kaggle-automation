import sys
from pathlib import Path

APP_DIR = str(Path(__file__).resolve().parent)
ROOT_DIR = str(Path(__file__).resolve().parent.parent)
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import config
import database
from celery import Celery
from celery.signals import worker_process_init

broker_url = config.REDIS_URL or "memory://"
result_backend = config.REDIS_URL or "cache+memory://"

celery_app = Celery(
    "kaggle_automation",
    broker=broker_url,
    backend=result_backend,
    include=["app.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    result_expires=86400,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "monitor-active-sessions": {
            "task": "app.tasks.monitor_active_sessions",
            "schedule": 30.0,
        },
        "reap-cancelling-runs": {
            "task": "app.tasks.reap_cancelling_runs",
            "schedule": 120.0,
        },
    },
)


@worker_process_init.connect
def _init_worker_db(**_kwargs) -> None:
    database.init_db()
