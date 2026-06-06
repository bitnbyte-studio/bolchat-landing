"""
Notification service — emit events to Redis Stream, worker persists them to
PostgreSQL and publishes to Redis Pub/Sub for SSE delivery.

Scale note: suitable for up to ~100 orgs on a single process.
Consumer groups and a separate worker process are only needed beyond that.
"""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from app.core.redis import redis_client
from app.database import async_session_factory
from app.models.notification import Notification

logger = logging.getLogger(__name__)

STREAM_KEY = "notifications:events"
PUBSUB_PREFIX = "notif:"
# Trim stream to last 5 000 events (enough for 100 orgs)
STREAM_MAXLEN = 5_000


async def emit(
    *,
    type: str,
    org_id: str | uuid.UUID,
    title: str,
    body: str = "",
    metadata: dict | None = None,
    user_id: str | uuid.UUID | None = None,
) -> None:
    """Publish a notification event to the Redis Stream.

    Non-blocking — callers fire-and-forget; the worker persists it.
    Swallows errors so a Redis outage never breaks core request flows.
    """
    try:
        payload = {
            "type": type,
            "org_id": str(org_id),
            "title": title,
            "body": body,
            "metadata": json.dumps(metadata or {}),
            "user_id": str(user_id) if user_id else "",
        }
        await redis_client.xadd(STREAM_KEY, payload, maxlen=STREAM_MAXLEN, approximate=True)
    except Exception:
        logger.warning("Failed to emit notification to Redis stream.", exc_info=True)


async def _persist_and_publish(data: dict) -> None:
    """Write one notification row to PostgreSQL and ping pub/sub."""
    async with async_session_factory() as db:
        notif = Notification(
            id=uuid.uuid4(),
            org_id=uuid.UUID(data["org_id"]),
            user_id=uuid.UUID(data["user_id"]) if data.get("user_id") else None,
            type=data["type"],
            title=data["title"],
            body=data.get("body") or None,
            metadata_=json.loads(data.get("metadata") or "{}"),
        )
        db.add(notif)
        await db.commit()

    # Pub/Sub ping so SSE clients get an immediate push
    try:
        channel = f"{PUBSUB_PREFIX}{data['org_id']}"
        payload = json.dumps({
            "id": str(notif.id),
            "type": notif.type,
            "title": notif.title,
            "body": notif.body or "",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        await redis_client.publish(channel, payload)
    except Exception:
        logger.warning("Failed to publish notification to pub/sub.", exc_info=True)


async def notification_worker() -> None:
    """
    Background asyncio task — reads from the Redis Stream and persists events.
    Started once during app lifespan; uses '$' so it only sees new events.
    Also runs notification cleanup every hour.
    """
    logger.info("Notification worker started.")
    last_id = "$"
    # Run first cleanup shortly after startup, then every hour
    _CLEANUP_INTERVAL = 3600  # seconds
    _last_cleanup = asyncio.get_event_loop().time() - (_CLEANUP_INTERVAL - 60)

    while True:
        try:
            results = await redis_client.xread(
                {STREAM_KEY: last_id}, count=50, block=2000
            )
            if not results:
                # Use idle time to run cleanup if due
                now = asyncio.get_event_loop().time()
                if now - _last_cleanup >= _CLEANUP_INTERVAL:
                    await _cleanup_notifications()
                    _last_cleanup = now
                continue

            for _stream, events in results:
                for event_id, raw in events:
                    # redis-py returns bytes keys when decode_responses=False
                    data = {
                        (k.decode() if isinstance(k, bytes) else k): (
                            v.decode() if isinstance(v, bytes) else v
                        )
                        for k, v in raw.items()
                    }
                    try:
                        await _persist_and_publish(data)
                    except Exception:
                        logger.error(
                            "Failed to persist notification.",
                            extra={"event_id": str(event_id), "type": data.get("type")},
                            exc_info=True,
                        )
                    last_id = event_id

            # Check cleanup after processing a batch too
            now = asyncio.get_event_loop().time()
            if now - _last_cleanup >= _CLEANUP_INTERVAL:
                await _cleanup_notifications()
                _last_cleanup = now

        except asyncio.CancelledError:
            logger.info("Notification worker shutting down.")
            return
        except Exception:
            logger.error("Notification worker error.", exc_info=True)
            await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# Cleanup helpers
# ---------------------------------------------------------------------------

async def _cleanup_notifications() -> None:
    """
    Prune stale / excess notifications:
      1. Delete read notifications older than `retention_days` days.
      2. For each org, delete the oldest rows beyond `max_per_org` total.
    Runs hourly inside the worker loop.
    """
    from app.config import settings  # lazy import to avoid circular

    retention_days: int = settings.notification_retention_days
    max_per_org: int = settings.notification_max_per_org
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)

    try:
        async with async_session_factory() as db:
            # 1. Delete read notifications past the retention window
            result = await db.execute(
                delete(Notification)
                .where(
                    Notification.read_at.is_not(None),
                    Notification.read_at < cutoff,
                )
                .returning(Notification.id)
            )
            expired_count = len(result.fetchall())

            # 2. Per-org cap — delete oldest rows beyond max_per_org
            #    Use a window function to rank rows per org by recency.
            pruned_count = 0
            # Fetch distinct org_ids that have notifications
            org_result = await db.execute(
                select(Notification.org_id).distinct()
            )
            org_ids = [r[0] for r in org_result.fetchall()]

            for org_id in org_ids:
                count_result = await db.execute(
                    select(func.count()).where(Notification.org_id == org_id)
                )
                total = count_result.scalar_one()
                if total > max_per_org:
                    # Delete oldest (total - max_per_org) rows for this org
                    excess = total - max_per_org
                    subq = (
                        select(Notification.id)
                        .where(Notification.org_id == org_id)
                        .order_by(Notification.created_at.asc())
                        .limit(excess)
                        .scalar_subquery()
                    )
                    cap_result = await db.execute(
                        delete(Notification)
                        .where(Notification.id.in_(subq))
                        .returning(Notification.id)
                    )
                    pruned_count += len(cap_result.fetchall())

            await db.commit()

        if expired_count or pruned_count:
            logger.info(
                "Notification cleanup: removed %d expired, %d over-cap.",
                expired_count,
                pruned_count,
            )

    except Exception:
        logger.error("Notification cleanup failed.", exc_info=True)
