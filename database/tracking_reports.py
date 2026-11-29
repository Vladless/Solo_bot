from sqlalchemy import DateTime, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from database.models import (
    Payment,
    SubscriptionEvent,
    TrackingSource,
    TrackingSourcePurchaseTotal,
    User,
    WebPageView,
)
from database.users import exclude_shadow_placeholders


def _attributed_users(sources):
    """Выбирает клиентов и дату их первого известного касания."""
    legacy_start = func.greatest(User.created_at, sources.c.created_at)
    return (
        select(
            User.id,
            User.tg_id,
            User.identity_id,
            User.username,
            User.first_name,
            User.last_name,
            User.source_code,
            User.trial,
            User.source_on_signup,
            User.source_assigned_at.is_(None).label("assigned_at_estimated"),
            func.coalesce(User.source_assigned_at, legacy_start).label("assigned_at"),
        )
        .join(sources, sources.c.code == User.source_code)
        .where(User.is_bot.is_not(True), exclude_shadow_placeholders())
        .cte("attributed_users")
    )


def _attributed_subscriptions(users):
    """Выбирает события подписок клиента после его первого известного источника."""
    event = SubscriptionEvent
    owner = or_(
        event.user_id == users.c.id,
        and_(event.user_id.is_(None), users.c.tg_id > 0, event.tg_id == users.c.tg_id),
    )
    return (
        select(
            event.id,
            event.created_at,
            event.event_type,
            event.source,
            users.c.id.label("user_id"),
            users.c.source_code,
            and_(event.event_type == "created", event.metadata_["is_trial"].astext == "true").label("trial_issued"),
        )
        .select_from(users)
        .join(event, owner)
        .where(event.created_at >= users.c.assigned_at, event.source.is_distinct_from("backfill"))
        .subquery()
    )


def _attributed_trials(users):
    """Определяет дату первой выдачи триала после назначения источника."""
    events = _attributed_subscriptions(users)
    return (
        select(events.c.source_code, events.c.user_id, func.min(events.c.created_at).label("trial_at"))
        .where(events.c.trial_issued)
        .group_by(events.c.source_code, events.c.user_id)
        .subquery()
    )


def _attributed_payments(users):
    """Выбирает успешные внешние зачисления после присвоения метки."""
    timestamp = Payment.metadata_["status_changed_at"].astext
    valid_timestamp = and_(
        timestamp.regexp_match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ]"),
        func.pg_input_is_valid(timestamp, "timestamp with time zone"),
    )
    explicit_zone = timestamp.regexp_match(r"([Zz]|[+-][0-9]{2}([0-9]{2}|:[0-9]{2})?)$")
    settled_at = case(
        (explicit_zone, func.timezone("UTC", cast(timestamp, DateTime(timezone=True)))),
        else_=cast(timestamp, DateTime),
    )
    paid_at = case(
        (valid_timestamp, settled_at),
        else_=func.timezone("UTC", func.timezone("Europe/Moscow", Payment.created_at)),
    )
    return (
        select(Payment.id, Payment.user_id, Payment.amount, paid_at.label("paid_at"), users.c.source_code)
        .join(users, users.c.id == Payment.user_id)
        .where(
            Payment.status == "success",
            Payment.amount > 0,
            func.lower(Payment.payment_system).notin_(PAYMENT_SYSTEMS_EXCLUDED),
            paid_at >= users.c.assigned_at,
        )
        .subquery()
    )


def _tagged_page_views(sources):
    """Сопоставляет просмотр с меткой, действовавшей в момент перехода."""
    return and_(
        or_(
            WebPageView.tracking_code == sources.c.code,
            and_(WebPageView.tracking_code.is_(None), WebPageView.utm_source == sources.c.code),
        ),
        WebPageView.created_at >= func.timezone("UTC", sources.c.created_at),
    )


def _source_summary(sources):
    """Агрегирует клиентов, платежи и веб-переходы независимо друг от друга."""
    users = _attributed_users(sources)
    trials = _attributed_trials(users)
    audience = (
        select(
            users.c.source_code,
            func.count().label("registrations"),
            func.count().filter(users.c.source_on_signup.is_(True)).label("signups"),
            func.count(trials.c.user_id).label("trials"),
        )
        .outerjoin(trials, trials.c.user_id == users.c.id)
        .group_by(users.c.source_code)
        .subquery()
    )
    payments = _attributed_payments(users)
    receipts = (
        select(
            payments.c.source_code,
            func.count(func.distinct(payments.c.user_id)).label("payments"),
            func.count().label("payment_count"),
            func.sum(payments.c.amount).label("total_amount"),
        )
        .group_by(payments.c.source_code)
        .subquery()
    )
    visits = (
        select(
            sources.c.code,
            func.count().label("web_visits"),
            func.count(func.distinct(func.nullif(WebPageView.visitor_id, "anon"))).label("web_visitors"),
        )
        .join(WebPageView, _tagged_page_views(sources))
        .group_by(sources.c.code)
        .subquery()
    )
    return (
        select(
            sources,
            func.coalesce(audience.c.registrations, 0).label("registrations"),
            func.coalesce(audience.c.signups, 0).label("signups"),
            func.coalesce(audience.c.trials, 0).label("trials"),
            func.coalesce(receipts.c.payments, 0).label("payments"),
            func.coalesce(receipts.c.payment_count, 0).label("payment_count"),
            func.coalesce(receipts.c.total_amount, 0.0).label("total_amount"),
            func.coalesce(visits.c.web_visits, 0).label("web_visits"),
            func.coalesce(visits.c.web_visitors, 0).label("web_visitors"),
        )
        .outerjoin(audience, audience.c.source_code == sources.c.code)
        .outerjoin(receipts, receipts.c.source_code == sources.c.code)
        .outerjoin(visits, visits.c.code == sources.c.code)
        .order_by(sources.c.created_at.desc(), sources.c.id.desc())
    )


async def get_all_tracking_sources(session: AsyncSession, *, limit: int | None = None, offset: int = 0) -> list[dict]:
    """Возвращает сводку по выбранной странице источников."""
    sources = select(TrackingSource).order_by(TrackingSource.created_at.desc(), TrackingSource.id.desc())
    sources = sources.limit(limit).offset(offset).cte("sources")
    rows = await session.execute(_source_summary(sources))
    return [dict(row) for row in rows.mappings()]


async def _monthly_report(session: AsyncSession, sources) -> list[dict]:
    """Группирует присвоения метки, первые и повторные платежи по месяцам UTC."""
    users = _attributed_users(sources)
    cohort_month = func.to_char(users.c.assigned_at, "YYYY-MM")
    cohorts = await session.execute(
        select(
            cohort_month.label("month"),
            func.count().label("registrations"),
            func.count().filter(users.c.source_on_signup.is_(True)).label("signups"),
        )
        .where(users.c.assigned_at.is_not(None))
        .group_by(cohort_month)
    )
    trial_users = _attributed_trials(users)
    trial_month = func.to_char(trial_users.c.trial_at, "YYYY-MM")
    trials = dict((await session.execute(select(trial_month, func.count()).group_by(trial_month))).all())
    payments = _attributed_payments(users)
    ordinal = func.row_number().over(partition_by=payments.c.user_id, order_by=(payments.c.paid_at, payments.c.id))
    ranked = select(payments, ordinal.label("ordinal")).subquery()
    payment_month = func.to_char(ranked.c.paid_at, "YYYY-MM")
    first = ranked.c.ordinal == 1
    repeated = ranked.c.ordinal > 1
    receipts = await session.execute(
        select(
            payment_month.label("month"),
            func.count().filter(first).label("new_purchases_count"),
            func.coalesce(func.sum(ranked.c.amount).filter(first), 0.0).label("new_purchases_amount"),
            func.count().filter(repeated).label("repeat_purchases_count"),
            func.coalesce(func.sum(ranked.c.amount).filter(repeated), 0.0).label("repeat_purchases_amount"),
        ).group_by(payment_month)
    )
    audience = {row.month: row for row in cohorts.mappings()}
    money = {row.month: row for row in receipts.mappings()}
    return [
        {
            "month": month,
            "registrations": 0,
            "signups": 0,
            "trials": trials.get(month, 0),
            "new_purchases_count": 0,
            "new_purchases_amount": 0.0,
            "repeat_purchases_count": 0,
            "repeat_purchases_amount": 0.0,
            **audience.get(month, {}),
            **money.get(month, {}),
        }
        for month in sorted(audience.keys() | money.keys() | trials.keys())
    ]


async def get_tracking_source_stats(session: AsyncSession, code: str) -> dict | None:
    """Возвращает воронку, помесячный отчёт и покупки по типам для одной метки."""
    sources = select(TrackingSource).where(TrackingSource.code == code).cte("sources")
    row = (await session.execute(_source_summary(sources))).mappings().one_or_none()
    if row is None:
        return None
    totals = TrackingSourcePurchaseTotal
    breakdown = await session.execute(
        select(totals.category, totals.purchase_count.label("count"), totals.amount_rub.label("amount"))
        .where(totals.source_code == code)
        .order_by(totals.category)
    )
    origin = func.coalesce(WebPageView.source, "web")
    entries = await session.execute(
        select(WebPageView.page_slug, origin.label("origin"), func.count().label("visits"))
        .select_from(sources)
        .join(WebPageView, _tagged_page_views(sources))
        .group_by(WebPageView.page_slug, origin)
        .order_by(func.count().desc(), WebPageView.page_slug, origin)
        .limit(12)
    )
    return {
        **row,
        "entry_pages": [dict(entry) for entry in entries.mappings()],
        "monthly": await _monthly_report(session, sources),
        "purchases_by_category": [dict(item) for item in breakdown.mappings()],
    }
