from datetime import UTC, datetime

from sqlalchemy import Float, String, and_, case, cast, func, literal, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import CLIENT_ORIGINS
from database.audit import attributed_actor_condition
from database.models import AuditEvent, Identity, TrackingSource
from database.tracking_reports import (
    _attributed_payments,
    _attributed_subscriptions,
    _attributed_trials,
    _attributed_users,
)
from services.user_audit import campaign_event_destination, campaign_event_kind, campaign_event_label


_LABELS = {
    "source_signup": "Регистрация по ссылке",
    "source_assigned": "Назначен источник",
    "trial_issued": "Выдан пробный период",
    "payment_received": "Успешное пополнение",
    "subscription_created": "Создана подписка",
    "subscription_renewed": "Продлена подписка",
    "subscription_deleted": "Подписка удалена",
    "subscription_expired": "Истёк срок подписки",
    "subscription_addons": "Докуплены опции подписки",
}


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _event_columns(event_id, at, kind, channel, *, result=None, path=None, metadata=None, amount=None):
    return (
        event_id.label("event_id"),
        at.label("at"),
        kind.label("kind"),
        channel.label("channel"),
        (result if result is not None else literal("success")).label("result"),
        (path if path is not None else literal(None, String)).label("path"),
        (metadata if metadata is not None else literal(None, JSONB)).label("metadata"),
        (amount if amount is not None else literal(None, Float)).label("amount"),
    )


def _audit_rows(users):
    event = AuditEvent
    origin = event.metadata_["origin"].astext
    purchase = event.event_type.startswith("campaign_purchase_", autoescape=True)
    amount = case(
        (
            and_(purchase, func.jsonb_typeof(event.metadata_["amount"]) == "number"),
            cast(event.metadata_["amount"].astext, Float),
        ),
    )
    channel = case(
        (and_(event.event_type.in_(("web_page_viewed", "trial_issued")), origin.in_(("web", "webapp", "pwa"))), origin),
        else_=event.channel,
    )
    return select(
        *_event_columns(
            event.id,
            event.created_at,
            event.event_type,
            channel,
            result=event.result,
            path=event.path_or_handler,
            metadata=func.jsonb_build_object(
                "page_slug", event.metadata_["page_slug"], "campaign", event.metadata_["campaign"]
            ),
            amount=amount,
        ),
    ).where(
        attributed_actor_condition(event, users),
        event.created_at >= users.c.assigned_at,
        event.event_type.notin_(("admin_user_source_assigned", "api_access", "audit_reset")),
    )


def _item(row) -> dict:
    kind = row["kind"]
    label = _LABELS.get(kind)
    destination = None
    if label is None:
        label = campaign_event_label(kind, row["path"], row["metadata"])
        destination = campaign_event_destination(kind, row["metadata"])
        kind = f"audit_{campaign_event_kind(kind, row['path'])}"
    return {
        "at": _utc(row["at"]),
        "kind": kind,
        "channel": row["channel"],
        "result": row["result"],
        "label": label,
        "destination": destination,
        "amount": row["amount"],
    }


def _users_for(code: str):
    sources = select(TrackingSource.code, TrackingSource.created_at).where(TrackingSource.code == code).cte("sources")
    return _attributed_users(sources)


async def get_source_journeys(
    session: AsyncSession, code: str, *, limit: int = 20, offset: int = 0, q: str | None = None
) -> dict | None:
    """Показывает страницу клиентов источника с подтверждёнными этапами пути."""
    if await session.scalar(select(TrackingSource.id).where(TrackingSource.code == code)) is None:
        return None
    cohort = _users_for(code)
    selected = select(cohort)
    needle = (q or "").strip().removeprefix("@").lower()
    if needle:
        full_name = func.concat_ws(" ", cohort.c.first_name, cohort.c.last_name)
        matches = [
            func.lower(cohort.c.username).contains(needle, autoescape=True),
            func.lower(full_name).contains(needle, autoescape=True),
        ]
        if needle.isascii() and needle.isdigit() and int(needle) <= 2**63 - 1:
            matches.append(cohort.c.id == int(needle))
        selected = selected.where(or_(*matches))
    users = (
        selected.order_by(cohort.c.assigned_at.desc().nulls_last(), cohort.c.id.desc())
        .limit(limit + 1)
        .offset(offset)
        .cte("page_users")
    )
    payments = _attributed_payments(users)
    receipts = (
        select(
            payments.c.user_id,
            func.count().label("payment_count"),
            func.sum(payments.c.amount).label("paid_amount"),
            func.min(payments.c.paid_at).label("first_paid_at"),
        )
        .group_by(payments.c.user_id)
        .subquery()
    )
    trials = _attributed_trials(users)
    last = (
        _audit_rows(users)
        .correlate(users)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .limit(1)
        .lateral()
    )
    query = (
        select(
            users, receipts.c.payment_count, receipts.c.paid_amount, receipts.c.first_paid_at, trials.c.trial_at, last
        )
        .select_from(users)
        .outerjoin(receipts, receipts.c.user_id == users.c.id)
        .outerjoin(trials, trials.c.user_id == users.c.id)
        .outerjoin(last, true())
        .order_by(users.c.assigned_at.desc().nulls_last(), users.c.id.desc())
    )
    rows = (await session.execute(query)).mappings().all()
    return {
        "items": [
            {
                "user_id": row["id"],
                "first_name": row["first_name"],
                "username": row["username"],
                "assigned_at": _utc(row["assigned_at"]),
                "assigned_at_estimated": row["assigned_at_estimated"],
                "source_on_signup": row["source_on_signup"],
                "trial_used": (row["trial"] or 0) > 0,
                "trial_at": _utc(row["trial_at"]),
                "first_paid_at": _utc(row["first_paid_at"]),
                "payment_count": row["payment_count"] or 0,
                "paid_amount": row["paid_amount"] or 0,
                "last_action": _item(row) if row["event_id"] is not None else None,
            }
            for row in rows[:limit]
        ],
        "has_more": len(rows) > limit,
    }


async def get_source_journey(
    session: AsyncSession, code: str, user_id: int, *, limit: int = 20, offset: int = 0
) -> dict | None:
    """Объединяет события клиента с момента закрепления конкретного источника."""
    cohort = _users_for(code)
    users = select(cohort).where(cohort.c.id == user_id).cte("journey_user")
    if await session.scalar(select(users.c.id)) is None:
        return None
    manual_assignment = (
        select(AuditEvent.id)
        .where(
            AuditEvent.entity_type == "user",
            AuditEvent.entity_id == cast(users.c.id, String),
            AuditEvent.event_type == "admin_user_source_assigned",
            AuditEvent.result == "success",
            AuditEvent.metadata_["campaign"].astext == users.c.source_code,
            AuditEvent.created_at >= users.c.assigned_at,
        )
        .correlate(users)
        .exists()
    )
    source_kind = case((users.c.source_on_signup.is_(True), "source_signup"), else_="source_assigned")
    source_channel = case(
        (manual_assignment, "admin"),
        (and_(users.c.source_on_signup.is_(True), Identity.signup_origin.in_(CLIENT_ORIGINS)), Identity.signup_origin),
    )
    assignment = (
        select(*_event_columns(literal(0), users.c.assigned_at, source_kind, source_channel))
        .select_from(users)
        .outerjoin(Identity, Identity.id == users.c.identity_id)
        .where(users.c.assigned_at.is_not(None))
    )
    payments = _attributed_payments(users)
    payment_rows = select(
        *_event_columns(
            payments.c.id,
            payments.c.paid_at,
            literal("payment_received"),
            literal(None, String),
            amount=payments.c.amount,
        )
    )
    subs = _attributed_subscriptions(users)
    sub_kind = case((subs.c.trial_issued, "trial_issued"), else_=literal("subscription_") + subs.c.event_type)
    sub_rows = select(*_event_columns(subs.c.id, subs.c.created_at, sub_kind, subs.c.source)).where(
        subs.c.event_type.in_(("created", "renewed", "deleted", "expired", "addons"))
    )
    audit_rows = _audit_rows(users).where(AuditEvent.event_type != "trial_issued")
    events = union_all(assignment, payment_rows, sub_rows, audit_rows).subquery()
    query = (
        select(events)
        .order_by(events.c.at.desc(), events.c.kind.asc(), events.c.event_id.desc())
        .limit(limit + 1)
        .offset(offset)
    )
    rows = (await session.execute(query)).mappings().all()
    return {"items": [_item(row) for row in rows[:limit]], "has_more": len(rows) > limit}
