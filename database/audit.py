from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import (
    DateTime as SQLADateTime,
    String,
    and_,
    cast,
    delete,
    desc,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from database.access.resolution import UserId, public_tg_id
from database.models import AuditEvent, Payment, TrackingSource, User
from database.timestamps import utc_now_naive


_AUDIT_TABLE_READY = False


async def ensure_audit_table(session: AsyncSession) -> None:
    global _AUDIT_TABLE_READY
    if _AUDIT_TABLE_READY:
        return
    connection = await session.connection()
    await connection.run_sync(AuditEvent.__table__.create, checkfirst=True)
    _AUDIT_TABLE_READY = True


async def delete_old_audit_events_db(
    session: AsyncSession,
    *,
    older_than_days: int = 90,
) -> int:
    await ensure_audit_table(session)
    threshold = utc_now_naive() - timedelta(days=older_than_days)
    stmt = delete(AuditEvent).where(AuditEvent.created_at < threshold)
    result = await session.execute(stmt)
    return result.rowcount or 0


async def fetch_audit_rows_db(
    session: AsyncSession,
    *,
    date_from: datetime,
    date_to: datetime,
    limit: int,
) -> list[tuple[str, str, int | None, str | None]]:
    await ensure_audit_table(session)
    stmt = (
        select(
            AuditEvent.path_or_handler,
            AuditEvent.result,
            AuditEvent.actor_tg_id,
            AuditEvent.actor_identity_id,
        )
        .where(
            AuditEvent.event_type != "audit_reset",
            AuditEvent.created_at >= date_from,
            AuditEvent.created_at < date_to,
        )
        .order_by(AuditEvent.created_at.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.all())


async def fetch_successful_payment_rows_db(
    session: AsyncSession,
    *,
    date_from: datetime,
    date_to: datetime,
    limit: int,
) -> list[tuple[str, str, int | None, str | None]]:
    success_at_expr = func.coalesce(
        cast(Payment.metadata_["status_changed_at"].astext, SQLADateTime),
        Payment.created_at,
    )
    stmt = (
        select(Payment.payment_system, Payment.payment_id, Payment.user_id, User.tg_id, User.identity_id)
        .outerjoin(User, User.id == Payment.user_id)
        .where(
            Payment.status == "success",
            Payment.payment_system.notin_(PAYMENT_SYSTEMS_EXCLUDED),
            success_at_expr >= date_from,
            success_at_expr < date_to,
        )
        .order_by(desc(success_at_expr))
        .limit(limit)
    )
    result = await session.execute(stmt)
    rows = []
    for payment_system, payment_id, user_id, tg_id, identity_id in result.all():
        actor_ref = public_tg_id(tg_id)
        if actor_ref is None and identity_id is None and user_id is not None:
            actor_ref = UserId(user_id)
        rows.append((f"payment_success:{payment_system or '-'}:{payment_id or '-'}", "success", actor_ref, identity_id))
    return rows


async def fetch_latest_audit_reset_db(
    session: AsyncSession,
    *,
    source: str = "db",
) -> datetime | None:
    await ensure_audit_table(session)
    stmt = select(func.max(AuditEvent.created_at)).where(
        AuditEvent.event_type == "audit_reset",
        AuditEvent.channel == "system",
        AuditEvent.path_or_handler == f"audit_reset:{source}",
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def create_audit_reset_marker_db(
    session: AsyncSession,
    *,
    source: str = "db",
    created_at: datetime | None = None,
) -> datetime:
    await ensure_audit_table(session)
    created = created_at or utc_now_naive()
    event = AuditEvent(
        event_type="audit_reset",
        channel="system",
        path_or_handler=f"audit_reset:{source}",
        result="success",
        created_at=created,
    )
    session.add(event)
    await session.flush()
    return created


async def fetch_existing_audit_request_ids_db(
    session: AsyncSession,
    request_ids: Iterable[str],
) -> set[str]:
    await ensure_audit_table(session)
    request_ids_list = sorted({rid for rid in request_ids if rid})
    if not request_ids_list:
        return set()
    stmt = select(AuditEvent.request_id).where(AuditEvent.request_id.in_(request_ids_list))
    result = await session.execute(stmt)
    return {rid for rid in result.scalars().all() if rid}


async def audit_user_tg_ref_is_ambiguous(session: AsyncSession, identity_id: str | None, tg_id: int | None) -> bool:
    """Проверяет коллизию старого Telegram-адреса с чужим users.id."""
    if not identity_id or tg_id is None:
        return False
    row = (await session.execute(select(User.identity_id).where(User.id == tg_id))).first()
    return row is not None and row.identity_id != identity_id


def attributed_actor_condition(events, users):
    """Связывает действие с клиентом, для назначения администратором проверяет адресата."""
    purchase = events.event_type.startswith("campaign_purchase_", autoescape=True)
    actor = or_(
        events.actor_identity_id == users.c.identity_id,
        and_(events.actor_identity_id.is_(None), users.c.tg_id > 0, events.actor_tg_id == users.c.tg_id),
    )
    return or_(
        and_(
            ~events.event_type.startswith("admin_user_", autoescape=True),
            ~purchase,
            events.event_type.notin_(("web_admin_action", "audit_reset", "trial_issued")),
            actor,
        ),
        and_(
            events.entity_id == cast(users.c.id, String),
            or_(
                and_(events.event_type == "trial_issued", events.entity_type == "billing_user"),
                and_(
                    events.metadata_["campaign"].astext == users.c.source_code,
                    or_(
                        and_(events.event_type == "admin_user_source_assigned", events.entity_type == "user"),
                        and_(purchase, events.entity_type == "billing_user"),
                    ),
                ),
            ),
        ),
    )


async def fetch_campaign_audit_page(
    session: AsyncSession,
    *,
    source: str | None,
    user_id: int | None,
    event_filter: str | None,
    include_api_requests: bool,
    before: datetime | None,
    before_id: int | None,
    after: datetime | None,
    after_id: int | None,
    limit: int,
):
    """Выбирает страницу сохранённого аудита после закрепления источника за клиентом."""
    from database.tracking_reports import _attributed_users

    source_query = select(TrackingSource.code, TrackingSource.name, TrackingSource.created_at)
    if source:
        source_query = source_query.where(TrackingSource.code == source)
    sources = source_query.cte("sources")
    users = _attributed_users(sources)
    event = AuditEvent
    query = (
        select(
            event.id,
            event.event_type,
            event.path_or_handler,
            event.channel,
            event.result,
            event.created_at,
            func.jsonb_build_object(
                "page_slug",
                event.metadata_["page_slug"],
                "campaign",
                event.metadata_["campaign"],
                "origin",
                event.metadata_["origin"],
            ).label("details"),
            users.c.id.label("user_id"),
            users.c.username,
            users.c.first_name,
            users.c.last_name,
            sources.c.name.label("source_name"),
            sources.c.code.label("source_code"),
        )
        .select_from(event)
        .join(users, and_(attributed_actor_condition(event, users), event.created_at >= users.c.assigned_at))
        .join(sources, sources.c.code == users.c.source_code)
    )
    if user_id is not None:
        query = query.where(users.c.id == user_id)
    if event_filter == "purchase":
        query = query.where(event.event_type.startswith("campaign_purchase_", autoescape=True))
    elif event_filter:
        query = query.where(event.event_type == event_filter)
    if not include_api_requests:
        query = query.where(event.event_type != "api_access")
    if before is not None:
        query = query.where(tuple_(event.created_at, event.id) < tuple_(before, before_id))
    if after is not None:
        query = query.where(tuple_(event.created_at, event.id) > tuple_(after, after_id))
        query = query.order_by(event.created_at, event.id)
    else:
        query = query.order_by(event.created_at.desc(), event.id.desc())
    rows = await session.execute(query.limit(limit + 1))
    return rows.mappings().all()


async def fetch_audit_events_db(
    session: AsyncSession,
    *,
    identity_id: str | None = None,
    tg_id: int | None = None,
    channel: str | None = None,
    event_type: str | None = None,
    event_types: Iterable[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[AuditEvent]:
    await ensure_audit_table(session)
    stmt = select(AuditEvent)
    actor_filters = []
    if identity_id:
        actor_filters.append(AuditEvent.actor_identity_id == identity_id)
        actor_filters.append(and_(AuditEvent.entity_type == "identity", AuditEvent.entity_id == identity_id))
    if tg_id is not None:
        tg_id_str = str(tg_id)
        ambiguous_user_ref = await audit_user_tg_ref_is_ambiguous(session, identity_id, tg_id)
        tg_filters = [
            AuditEvent.actor_tg_id == tg_id,
            and_(AuditEvent.entity_type == "telegram_user", AuditEvent.entity_id == tg_id_str),
        ]
        if not ambiguous_user_ref:
            tg_filters.append(
                and_(
                    AuditEvent.entity_type == "user",
                    AuditEvent.entity_id == tg_id_str,
                    ~AuditEvent.event_type.startswith("admin_user_", autoescape=True),
                )
            )
        tg_match = or_(*tg_filters)
        if identity_id:
            tg_match = and_(
                AuditEvent.actor_identity_id.is_(None),
                tg_match,
                or_(
                    AuditEvent.entity_type.is_(None),
                    AuditEvent.entity_type != "identity",
                    AuditEvent.entity_id.is_(None),
                    AuditEvent.entity_id == identity_id,
                ),
            )
            if ambiguous_user_ref:
                tg_match = and_(
                    tg_match,
                    or_(
                        AuditEvent.entity_type.is_(None),
                        AuditEvent.entity_type != "user",
                        AuditEvent.entity_id.is_(None),
                        AuditEvent.entity_id != tg_id_str,
                    ),
                )
        actor_filters.append(tg_match)
    if actor_filters:
        stmt = stmt.where(or_(*actor_filters))
    if channel:
        stmt = stmt.where(AuditEvent.channel == channel)
    if event_type:
        stmt = stmt.where(AuditEvent.event_type == event_type)
    event_types_list = sorted(event_types) if event_types else None
    if event_types_list:
        stmt = stmt.where(AuditEvent.event_type.in_(event_types_list))
    stmt = stmt.order_by(desc(AuditEvent.created_at), desc(AuditEvent.id)).limit(limit).offset(offset)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def fetch_audit_events_db_window(
    session: AsyncSession,
    *,
    identity_id: str | None = None,
    tg_id: int | None = None,
    channel: str | None = None,
    event_type: str | None = None,
    event_types: Iterable[str] | None = None,
    limit: int = 5000,
) -> list[AuditEvent]:
    return await fetch_audit_events_db(
        session,
        identity_id=identity_id,
        tg_id=tg_id,
        channel=channel,
        event_type=event_type,
        event_types=event_types,
        limit=limit,
        offset=0,
    )
