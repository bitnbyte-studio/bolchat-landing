"""
Notifications API — REST endpoints + SSE stream.
All endpoints scoped to the authenticated user's organization.
"""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, func, or_, select, update

from app.core.redis import redis_client
from app.dependencies import CurrentUserDep, DatabaseDep
from app.models.notification import Notification
from app.services.notifications import PUBSUB_PREFIX

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])


def _serialize(n: Notification) -> dict:
    return {
        "id": str(n.id),
        "type": n.type,
        "title": n.title,
        "body": n.body,
        "metadata": n.metadata_,
        "read_at": n.read_at.isoformat() if n.read_at else None,
        "created_at": n.created_at.isoformat(),
    }


@router.get("")
async def list_notifications(
    current_user: CurrentUserDep,
    db: DatabaseDep,
    limit: int = Query(default=20, le=50),
    offset: int = Query(default=0, ge=0),
):
    """Return the most recent notifications for the current org."""
    org_id = current_user.organization_id
    stmt = (
        select(Notification)
        .where(
            and_(
                Notification.org_id == org_id,
                or_(Notification.user_id == None, Notification.user_id == current_user.id),
            )
        )
        .order_by(Notification.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(stmt)
    rows = result.scalars().all()
    return {"success": True, "data": [_serialize(r) for r in rows]}


@router.get("/unread-count")
async def unread_count(current_user: CurrentUserDep, db: DatabaseDep):
    """Lightweight count for the navbar badge."""
    org_id = current_user.organization_id
    stmt = select(func.count()).where(
        and_(
            Notification.org_id == org_id,
            or_(Notification.user_id == None, Notification.user_id == current_user.id),
            Notification.read_at == None,
        )
    )
    count = (await db.execute(stmt)).scalar_one()
    return {"success": True, "data": {"count": count}}


@router.patch("/{notification_id}/read")
async def mark_read(
    notification_id: uuid.UUID,
    current_user: CurrentUserDep,
    db: DatabaseDep,
):
    """Mark a single notification as read."""
    stmt = (
        update(Notification)
        .where(
            and_(
                Notification.id == notification_id,
                Notification.org_id == current_user.organization_id,
            )
        )
        .values(read_at=datetime.now(timezone.utc))
    )
    result = await db.execute(stmt)
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Notification not found.")
    await db.commit()
    return {"success": True}


@router.patch("/read-all")
async def mark_all_read(current_user: CurrentUserDep, db: DatabaseDep):
    """Mark every unread notification for this org as read."""
    stmt = (
        update(Notification)
        .where(
            and_(
                Notification.org_id == current_user.organization_id,
                Notification.read_at == None,
            )
        )
        .values(read_at=datetime.now(timezone.utc))
    )
    await db.execute(stmt)
    await db.commit()
    return {"success": True}


@router.get("/stream")
async def notification_stream(current_user: CurrentUserDep):
    """
    Server-Sent Events stream.  The client subscribes once and receives
    real-time pushes whenever a new notification is emitted for this org.
    """
    org_id = str(current_user.organization_id)
    channel = f"{PUBSUB_PREFIX}{org_id}"

    async def event_generator():
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(channel)
        try:
            # Send a comment immediately so the browser confirms connection
            yield ": connected\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(pubsub.get_message(ignore_subscribe_messages=True), timeout=25)
                except asyncio.TimeoutError:
                    # Keepalive ping every 25 s to prevent proxy timeouts
                    yield ": ping\n\n"
                    continue

                if msg and msg["type"] == "message":
                    data = msg["data"]
                    if isinstance(data, bytes):
                        data = data.decode()
                    yield f"data: {data}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable nginx buffering
        },
    )
