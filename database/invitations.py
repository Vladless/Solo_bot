from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from database.models import Identity, InvitationEvent, User


InvitationKind = Literal["gift", "referral", "partner", "utm"]
InvitationAudience = Literal["new", "existing", "unknown", "all"]
_MOSCOW = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class InvitationFilters:
    kind: InvitationKind | None = None
    audience: InvitationAudience = "new"
    source_code: str | None = None
    since: date | None = None
    until: date | None = None
    contest_start: datetime | None = None
    contest_end: datetime | None = None
    as_of: datetime | None = None


async def lock_invitation_users(session: AsyncSession, inviter_id: int, invitee_id: int) -> None:
    """Защищает выбор владельца получателя и разрешает одновременные приглашения одного отправителя."""
    for user_id in sorted({inviter_id, invitee_id}):
        query = select(User.id).where(User.id == user_id)
        await session.execute(query.with_for_update(key_share=True, read=user_id != invitee_id))


async def record_invitation(
    session: AsyncSession,
    *,
    kind: InvitationKind,
    reference: str,
    invitee_id: int,
    inviter_id: int | None,
    is_new: bool | None,
    source_code: str | None = None,
    eligible: bool = True,
    new_only: bool = False,
) -> bool:
    """Записывает состоявшееся приглашение один раз в транзакции операции."""
    if inviter_id == invitee_id:
        return False
    source = source_code
    if source is None:
        source = select(User.source_code).where(User.id == invitee_id).scalar_subquery()
    statement = (
        insert(InvitationEvent)
        .values(
            kind=kind,
            reference=reference,
            invitee_id=invitee_id,
            inviter_id=inviter_id,
            is_new=is_new,
            source_code=source,
            eligible=eligible and (not new_only or is_new is True),
            new_only=new_only,
        )
        .on_conflict_do_nothing(index_elements=["kind", "reference", "invitee_id"])
        .returning(InvitationEvent.id)
    )
    return (await session.execute(statement)).scalar_one_or_none() is not None


async def merge_invitation_users(
    session: AsyncSession, source_id: int, target_id: int, *, later_user_id: int | None = None
) -> None:
    """Объединяет журнал двух заблокированных учётных записей."""
    if source_id == target_id:
        return
    event = InvitationEvent
    owners = (source_id, target_id)
    if later_user_id is not None:
        if later_user_id not in owners:
            raise ValueError("Поздний аккаунт должен участвовать в объединении")
        await session.execute(
            update(event)
            .where(event.invitee_id == later_user_id, event.is_new.is_(True))
            .values(is_new=False, eligible=and_(event.eligible, event.new_only.is_(False)))
            .execution_options(synchronize_session=False)
        )
    await session.execute(delete(event).where(event.inviter_id.in_(owners), event.invitee_id.in_(owners)))
    duplicates = (
        select(
            event.id,
            func.row_number()
            .over(
                partition_by=(event.kind, event.reference),
                order_by=(event.is_new.is_(True).desc(), event.occurred_at, event.id),
            )
            .label("position"),
        )
        .where(event.invitee_id.in_(owners))
        .subquery()
    )
    await session.execute(
        delete(event)
        .where(event.id.in_(select(duplicates.c.id).where(duplicates.c.position > 1)))
        .execution_options(synchronize_session=False)
    )
    await session.execute(update(event).where(event.invitee_id == source_id).values(invitee_id=target_id))
    await session.execute(update(event).where(event.inviter_id == source_id).values(inviter_id=target_id))


def _shares_identity(user, identity):
    """Сопоставляет клиента с идентичностью, включая отложенную привязку Telegram."""
    return or_(user.identity_id == identity.id, and_(user.identity_id.is_(None), user.tg_id == identity.tg_id))


def _ranked_invitations(filters: InvitationFilters):
    """Распределяет один билет на приглашённого среди подходящих записей выборки."""
    event = InvitationEvent
    inviter = aliased(User)
    eligible = and_(event.eligible.is_(True), inviter.id.is_not(None), inviter.is_bot.is_not(True))
    statement = (
        select(
            event.id,
            event.kind,
            event.source_code,
            event.occurred_at,
            event.is_new,
            event.eligible,
            event.invitee_id,
            event.inviter_id,
        )
        .select_from(event)
        .join(User, User.id == event.invitee_id)
        .outerjoin(inviter, inviter.id == event.inviter_id)
        .where(User.is_bot.is_not(True))
    )
    partition = (event.invitee_id,)
    if filters.contest_start is not None:
        identity = aliased(Identity)
        start_utc = filters.contest_start.astimezone(UTC).replace(tzinfo=None)
        sibling = aliased(User)
        earlier_billing = (
            select(sibling.id)
            .where(
                _shares_identity(sibling, identity),
                sibling.id != User.id,
                or_(sibling.created_at < start_utc, sibling.created_at.is_(None)),
            )
            .correlate(User, identity)
            .exists()
        )
        statement = statement.outerjoin(identity, _shares_identity(User, identity)).where(
            event.is_new.is_(True),
            event.occurred_at >= filters.contest_start,
            User.created_at >= start_utc,
            or_(identity.id.is_(None), and_(identity.created_at >= start_utc, ~earlier_billing)),
        )
        eligible = and_(eligible, _shares_identity(inviter, identity).is_not(True))
        partition = (identity.id, case((identity.id.is_(None), event.invitee_id)))
        if filters.contest_end is not None:
            statement = statement.where(event.occurred_at < filters.contest_end)
        if filters.as_of is not None:
            statement = statement.where(event.occurred_at <= filters.as_of)
        first_seen = case(
            (identity.id.is_(None), User.created_at),
            (User.created_at <= identity.created_at, User.created_at),
            else_=identity.created_at,
        )
        if filters.contest_end is not None:
            statement = statement.where(first_seen < filters.contest_end.astimezone(UTC).replace(tzinfo=None))
        if filters.as_of is not None:
            statement = statement.where(first_seen <= filters.as_of.astimezone(UTC).replace(tzinfo=None))
    statement = statement.add_columns(
        eligible.label("can_enter"),
        func.row_number()
        .over(partition_by=partition, order_by=(eligible.desc(), event.occurred_at, event.id))
        .label("position"),
    )
    if filters.kind:
        statement = statement.where(event.kind == filters.kind)
    if filters.source_code:
        statement = statement.where(event.source_code == filters.source_code)
    if filters.audience != "all":
        statement = statement.where(
            event.is_new.is_({"new": True, "existing": False, "unknown": None}[filters.audience])
        )
    if filters.since and filters.since != date.min:
        statement = statement.where(event.occurred_at >= datetime.combine(filters.since, time.min, _MOSCOW))
    if filters.until and filters.until != date.max:
        end = datetime.combine(filters.until + timedelta(days=1), time.min, _MOSCOW)
        statement = statement.where(event.occurred_at < end)
    return statement.subquery()


def invitation_events(filters: InvitationFilters):
    """Выбирает события и вклад каждого приглашения в текущий розыгрыш."""
    ranked = _ranked_invitations(filters)
    r = ranked.c
    inviter = aliased(User)
    return (
        select(
            r.id,
            r.kind,
            r.source_code,
            r.occurred_at,
            r.is_new,
            r.eligible,
            r.can_enter,
            r.invitee_id,
            r.inviter_id,
            User.username.label("invitee_username"),
            User.first_name.label("invitee_name"),
            inviter.username.label("inviter_username"),
            inviter.first_name.label("inviter_name"),
            and_(r.can_enter, r.position == 1).label("ticket"),
        )
        .select_from(ranked)
        .join(User, User.id == r.invitee_id)
        .outerjoin(inviter, inviter.id == r.inviter_id)
        .order_by(r.occurred_at.desc(), r.id.desc())
    )


def invitation_counts(filters: InvitationFilters):
    """Группирует уникальных приглашённых по участникам выборки."""
    r = _ranked_invitations(filters).c
    return (
        select(r.inviter_id, func.count().label("weight"))
        .where(r.can_enter, r.position == 1)
        .group_by(r.inviter_id)
        .subquery()
    )


def invitation_participants(filters: InvitationFilters):
    """Считает вес, общий тираж и непересекающиеся номера билетов участников."""
    counts = invitation_counts(filters)
    c = counts.c
    order = (c.weight.desc(), c.inviter_id)
    last = func.sum(c.weight).over(order_by=order, rows=(None, 0))
    return (
        select(
            c.inviter_id,
            User.username,
            User.first_name,
            c.weight,
            (last - c.weight + 1).label("first_ticket"),
            last.label("last_ticket"),
            func.sum(c.weight).over().label("total_tickets"),
        )
        .select_from(counts)
        .join(User, User.id == c.inviter_id)
        .order_by(*order)
    )
