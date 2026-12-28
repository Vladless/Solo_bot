import uuid

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import TelegramId, resolve_user_optional
from database.models import ScheduledBroadcast
from database.models.notifications import BroadcastDelivery


LEASE_SECONDS = 60
SCHEDULED_BROADCAST_STATUS_DRAFT = "draft"
SCHEDULED_BROADCAST_STATUS_SCHEDULED = "scheduled"
SCHEDULED_BROADCAST_STATUS_RUNNING = "running"
SCHEDULED_BROADCAST_STATUS_SENT = "sent"
SCHEDULED_BROADCAST_STATUS_CANCELLED = "cancelled"
SCHEDULED_BROADCAST_STATUS_FAILED = "failed"

EDITABLE_SCHEDULED_BROADCAST_STATUSES = {
    SCHEDULED_BROADCAST_STATUS_DRAFT,
    SCHEDULED_BROADCAST_STATUS_SCHEDULED,
    SCHEDULED_BROADCAST_STATUS_FAILED,
}


async def create_scheduled_broadcast(
    session: AsyncSession,
    *,
    created_by_tg_id: int | None,
    send_to: str,
    cluster_name: str | None,
    text: str,
    photo: str | None,
    keyboard_json: dict | None,
    scheduled_for: datetime,
    workers: int,
    messages_per_second: int,
    status: str = SCHEDULED_BROADCAST_STATUS_SCHEDULED,
    channel: str = "both",
) -> ScheduledBroadcast:
    created_by_uid = None
    mirror_tg = created_by_tg_id
    if created_by_tg_id is not None:
        cu = await resolve_user_optional(session, TelegramId(created_by_tg_id))
        if cu is not None:
            created_by_uid = cu.id
            mirror_tg = cu.tg_id
    broadcast = ScheduledBroadcast(
        created_by_user_id=created_by_uid,
        created_by_tg_id=mirror_tg,
        send_to=send_to,
        channel=channel,
        cluster_name=cluster_name,
        text=text,
        photo=photo,
        keyboard_json=keyboard_json,
        scheduled_for=scheduled_for,
        workers=workers,
        messages_per_second=messages_per_second,
        status=status,
    )
    session.add(broadcast)
    await session.flush()
    await session.refresh(broadcast)
    return broadcast


async def get_scheduled_broadcast(session: AsyncSession, broadcast_id: str) -> ScheduledBroadcast | None:
    result = await session.execute(
        select(ScheduledBroadcast)
        .where(ScheduledBroadcast.id == broadcast_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def list_scheduled_broadcasts(
    session: AsyncSession,
    *,
    statuses: list[str] | None = None,
    created_by_tg_id: int | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[ScheduledBroadcast]:
    stmt = select(ScheduledBroadcast)
    if statuses:
        stmt = stmt.where(ScheduledBroadcast.status.in_(statuses))
    if created_by_tg_id is not None:
        stmt = stmt.where(ScheduledBroadcast.created_by_tg_id == created_by_tg_id)
    priority = case((ScheduledBroadcast.status == "running", 0), (ScheduledBroadcast.status == "scheduled", 1), else_=2)
    queued_time = case((ScheduledBroadcast.status == "scheduled", ScheduledBroadcast.scheduled_for))
    stmt = stmt.order_by(priority, queued_time.asc(), ScheduledBroadcast.created_at.desc())
    stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 100)))
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def update_scheduled_broadcast(
    session: AsyncSession,
    broadcast_id: str,
    **values,
) -> ScheduledBroadcast | None:
    values["updated_at"] = datetime.utcnow()
    result = await session.execute(
        update(ScheduledBroadcast)
        .where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status.in_(EDITABLE_SCHEDULED_BROADCAST_STATUSES),
            ~select(BroadcastDelivery.user_id).where(BroadcastDelivery.broadcast_id == broadcast_id).exists(),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        return None
    return await get_scheduled_broadcast(session, broadcast_id)


async def cancel_scheduled_broadcast(session: AsyncSession, broadcast_id: str) -> ScheduledBroadcast | None:
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(ScheduledBroadcast)
        .where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status.in_({*EDITABLE_SCHEDULED_BROADCAST_STATUSES, SCHEDULED_BROADCAST_STATUS_RUNNING}),
        )
        .values(
            status=SCHEDULED_BROADCAST_STATUS_CANCELLED,
            cancelled_at=now,
            updated_at=datetime.utcnow(),
        )
    )
    if not result.rowcount:
        return None
    return await get_scheduled_broadcast(session, broadcast_id)


async def claim_due_scheduled_broadcasts(session: AsyncSession, limit: int = 10) -> list[ScheduledBroadcast]:
    now = datetime.now(timezone.utc)
    due = or_(
        and_(ScheduledBroadcast.status == "scheduled", ScheduledBroadcast.scheduled_for <= now),
        and_(ScheduledBroadcast.status == "running", ScheduledBroadcast.lease_until <= now),
    )
    ids = await session.scalars(
        select(ScheduledBroadcast.id)
        .where(due)
        .order_by(ScheduledBroadcast.scheduled_for, ScheduledBroadcast.created_at)
        .limit(max(1, min(limit, 50)))
        .with_for_update(skip_locked=True)
    )
    claimed = []
    for broadcast_id in ids.all():
        row = await session.scalar(
            update(ScheduledBroadcast)
            .where(ScheduledBroadcast.id == broadcast_id, due)
            .values(
                status="running",
                worker_token=str(uuid.uuid4()),
                lease_until=now + timedelta(seconds=LEASE_SECONDS),
                started_at=func.coalesce(ScheduledBroadcast.started_at, now),
                cancelled_at=None,
                error_text=None,
            )
            .returning(ScheduledBroadcast)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        if row is not None:
            claimed.append(row)
    return claimed


async def start_scheduled_broadcast(session: AsyncSession, broadcast_id: str) -> ScheduledBroadcast | None:
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(ScheduledBroadcast)
        .where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status.in_(EDITABLE_SCHEDULED_BROADCAST_STATUSES),
        )
        .values(
            status=SCHEDULED_BROADCAST_STATUS_RUNNING,
            worker_token=str(uuid.uuid4()),
            lease_until=now + timedelta(seconds=LEASE_SECONDS),
            scheduled_for=now,
            started_at=now,
            cancelled_at=None,
            error_text=None,
            updated_at=datetime.utcnow(),
        )
    )
    if not result.rowcount:
        return None
    return await get_scheduled_broadcast(session, broadcast_id)


async def _owns_job(session, broadcast_id: str, token: str) -> bool:
    """Не даёт старому процессу завершить уже перехваченную рассылку."""
    return bool(
        await session.scalar(
            select(ScheduledBroadcast.id)
            .where(ScheduledBroadcast.id == broadcast_id, ScheduledBroadcast.worker_token == token)
            .with_for_update()
        )
    )


async def clear_deliveries(session, broadcast_id: str) -> None:
    """Удаляет адреса после окончательной фиксации результата."""
    await session.execute(delete(BroadcastDelivery).where(BroadcastDelivery.broadcast_id == broadcast_id))


def _summary(result: dict) -> dict:
    """Исключает служебные адреса из хранимой статистики."""
    if "stats" not in result:
        return result
    private = {"blocked_user_ids", "blocked_user_pairs", "blocked_observed_at", "reachable_at"}
    return {**result, "stats": {key: value for key, value in result["stats"].items() if key not in private}}


async def mark_scheduled_broadcast_sent(
    session: AsyncSession,
    broadcast_id: str,
    stats: dict,
    *,
    worker_token: str | None = None,
) -> ScheduledBroadcast | None:
    if worker_token and not await _owns_job(session, broadcast_id, worker_token):
        return await get_scheduled_broadcast(session, broadcast_id)
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(ScheduledBroadcast)
        .where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status == SCHEDULED_BROADCAST_STATUS_RUNNING,
        )
        .values(
            status=SCHEDULED_BROADCAST_STATUS_SENT,
            sent_at=now,
            stats_json=_summary(stats),
            error_text=None,
            updated_at=datetime.utcnow(),
        )
    )
    if not result.rowcount:
        await session.execute(
            update(ScheduledBroadcast)
            .where(
                ScheduledBroadcast.id == broadcast_id,
                ScheduledBroadcast.status == SCHEDULED_BROADCAST_STATUS_CANCELLED,
            )
            .values(stats_json=_summary(stats), updated_at=datetime.utcnow())
        )
    if worker_token:
        await clear_deliveries(session, broadcast_id)
    return await get_scheduled_broadcast(session, broadcast_id)


async def mark_scheduled_broadcast_cancelled(
    session: AsyncSession,
    broadcast_id: str,
    stats: dict | None = None,
    *,
    worker_token: str | None = None,
) -> ScheduledBroadcast | None:
    """Сохраняет остановку запущенной рассылки и её частичный результат."""
    if worker_token and not await _owns_job(session, broadcast_id, worker_token):
        return await get_scheduled_broadcast(session, broadcast_id)
    now = datetime.now(timezone.utc)
    values = {
        "status": SCHEDULED_BROADCAST_STATUS_CANCELLED,
        "cancelled_at": func.coalesce(ScheduledBroadcast.cancelled_at, now),
        "sent_at": None,
        "error_text": None,
        "updated_at": datetime.utcnow(),
    }
    if stats is not None:
        values["stats_json"] = _summary(stats)
    await session.execute(
        update(ScheduledBroadcast)
        .where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status.in_((SCHEDULED_BROADCAST_STATUS_RUNNING, SCHEDULED_BROADCAST_STATUS_CANCELLED)),
        )
        .values(**values)
    )
    if worker_token:
        await clear_deliveries(session, broadcast_id)
    return await get_scheduled_broadcast(session, broadcast_id)


async def mark_scheduled_broadcast_failed(
    session: AsyncSession,
    broadcast_id: str,
    error_text: str,
    *,
    worker_token: str | None = None,
) -> ScheduledBroadcast | None:
    if worker_token and not await _owns_job(session, broadcast_id, worker_token):
        return await get_scheduled_broadcast(session, broadcast_id)
    await session.execute(
        update(ScheduledBroadcast)
        .where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status == SCHEDULED_BROADCAST_STATUS_RUNNING,
        )
        .values(
            status=SCHEDULED_BROADCAST_STATUS_FAILED,
            error_text=error_text,
            updated_at=datetime.utcnow(),
        )
    )
    return await get_scheduled_broadcast(session, broadcast_id)
