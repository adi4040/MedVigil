from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "medv_ingestion",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.workers.tasks", "app.workers.embedding_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="document_ingestion",
    task_routes={
        "app.workers.tasks.*": {"queue": "document_ingestion"},
        "app.workers.embedding_tasks.*": {"queue": "document_embedding"},
    },
)
