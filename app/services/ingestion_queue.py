from redis import Redis
from rq import Queue

from app.config import settings


def get_redis_connection() -> Redis:
    return Redis.from_url(settings.redis_url)


def get_ingestion_queue() -> Queue:
    return Queue(settings.ingestion_queue_name, connection=get_redis_connection())


def enqueue_document_ingestion(document_id: str) -> None:
    queue = get_ingestion_queue()
    queue.enqueue(
        "app.workers.document_ingestion.ingest_document",
        document_id,
        job_timeout=settings.ingestion_job_timeout_seconds,
        failure_ttl=86400,
        result_ttl=86400,
    )
