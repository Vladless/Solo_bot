from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, distinct, exists, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from database.access.resolution import TelegramId, UserId, public_tg_id
from database.bans import telegram_chat_blocked
from database.models import BlockedUser, Identity, Key, ManualBan, Payment, Server, Tariff, User


def _not_banned(user_id_col):
    return ~telegram_chat_blocked(user_id_col, User.tg_id) & ~exists().where(
        ManualBan.user_id == user_id_col,
        (ManualBan.until.is_(None)) | (ManualBan.until > datetime.now(timezone.utc)),
    )


def is_telegram_chat_id(tg_id: int | None) -> bool:
    return tg_id is not None and tg_id > 0


ALL_CHANNELS = ("bot", "site", "email")


def parse_channels(channel: str | None) -> list[str]:
    if not channel:
        return ["bot", "site"]
    if channel == "both":
        return ["bot", "site"]
    parts = {p.strip() for p in channel.split(",") if p.strip()}
    ordered = [c for c in ALL_CHANNELS if c in parts]
    return ordered or ["bot", "site"]


def channels_to_str(channels) -> str:
    selected = set(channels)
    ordered = [c for c in ALL_CHANNELS if c in selected]
    return ",".join(ordered) if ordered else "bot,site"


def _email_exists(identity_col):
    return exists(select(1).select_from(Identity).where(and_(Identity.id == identity_col, Identity.email.isnot(None))))


def _reachability_filters(tg_col, identity_col, *, channel: str | None, telegram_only: bool, canonical: bool = False):
    filters = [] if canonical else [tg_col.isnot(None)]
    if channel is not None:
        channels = parse_channels(channel)
        conds = []
        if "bot" in channels:
            conds.append(tg_col > 0)
        if "site" in channels:
            conds.append(identity_col.isnot(None))
        if "email" in channels:
            conds.append(_email_exists(identity_col))
        if conds:
            filters.append(or_(*conds))
    elif telegram_only:
        filters.append(tg_col > 0)
    return filters


async def get_recipient_emails(session: AsyncSession, tg_ids: list[int]) -> dict[int, str]:
    if not tg_ids:
        return {}
    emails: dict[int, str] = {}
    batch_size = 10_000
    for offset in range(0, len(tg_ids), batch_size):
        batch = tg_ids[offset : offset + batch_size]
        result = await session.execute(
            select(User.tg_id, Identity.email)
            .join(Identity, User.identity_id == Identity.id)
            .where(User.tg_id.in_(batch), Identity.email.isnot(None))
        )
        emails.update({row[0]: row[1] for row in result.all() if row[1]})
    return emails


@dataclass(frozen=True)
class RegistrationPeriod:
    since: date
    until: date | None = None

    def __post_init__(self):
        if not self.since:
            raise ValueError("Укажите начальную дату регистрации.")
        if self.until and self.until < self.since:
            raise ValueError("Конечная дата не может быть раньше начальной.")
        if self.since == date.min:
            raise ValueError("Проверьте начальную дату регистрации.")

    def encode(self) -> str:
        """Сохраняет одну дату или период в параметре аудитории."""
        return f"{self.since}/{self.until}" if self.until else self.since.isoformat()

    @classmethod
    def parse(cls, value: str | None) -> "RegistrationPeriod":
        """Читает даты из параметра аудитории."""
        start, separator, end = (value or "").partition("/")
        try:
            since = date.fromisoformat(start)
            until = date.fromisoformat(end) if separator else None
        except ValueError as exc:
            raise ValueError("Проверьте даты регистрации.") from exc
        period = cls(since, until)
        if period.encode() != value:
            raise ValueError("Укажите даты регистрации в формате ГГГГ-ММ-ДД.")
        return period

    def utc_bounds(self) -> tuple[datetime, datetime | None]:
        """Переводит обе границы московских суток в UTC базы."""
        moscow = ZoneInfo("Europe/Moscow")
        start = datetime.combine(self.since, time.min, moscow).astimezone(timezone.utc).replace(tzinfo=None)
        end = None
        if self.until:
            end = datetime.combine(self.until, time.max, moscow).astimezone(timezone.utc).replace(tzinfo=None)
        return start, end


async def get_recipients(
    session: AsyncSession,
    send_to: str,
    cluster_name: str | None = None,
    *,
    telegram_only: bool = False,
    channel: str | None = None,
    canonical: bool = False,
) -> tuple[list[int], int]:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    query = None
    recipient_col = User.id if canonical else User.tg_id

    tg_filters = _reachability_filters(
        User.tg_id, User.identity_id, channel=channel, telegram_only=telegram_only, canonical=canonical
    )

    if send_to == "trial_restored":
        return [], 0
    if send_to == "joined_since":
        start, end = RegistrationPeriod.parse(cluster_name).utc_bounds()
        query = select(distinct(recipient_col)).where(
            User.tg_id > 0, User.created_at >= start, *tg_filters, _not_banned(User.id)
        )
        if end is not None:
            query = query.where(User.created_at <= end)

    elif send_to == "subscribed":
        query = (
            select(distinct(recipient_col))
            .join(Key, Key.user_id == User.id)
            .where(Key.expiry_time > now_ms)
            .where(*tg_filters)
            .where(_not_banned(User.id))
        )

    elif send_to == "unsubscribed":
        unsub_base = (
            select(User.id.label("uid"), User.tg_id, User.identity_id)
            .outerjoin(Key, User.id == Key.user_id)
            .group_by(User.id, User.tg_id, User.identity_id)
            .having(func.count(Key.client_id) == 0)
            .union_all(
                select(User.id.label("uid"), User.tg_id, User.identity_id)
                .join(Key, User.id == Key.user_id)
                .group_by(User.id, User.tg_id, User.identity_id)
                .having(func.max(Key.expiry_time) <= now_ms)
            )
        ).subquery()
        unsub_tg_filters = _reachability_filters(
            unsub_base.c.tg_id,
            unsub_base.c.identity_id,
            channel=channel,
            telegram_only=telegram_only,
            canonical=canonical,
        )
        query = (
            select(distinct(unsub_base.c.uid if canonical else unsub_base.c.tg_id))
            .select_from(unsub_base)
            .where(*unsub_tg_filters)
            .where(
                ~telegram_chat_blocked(unsub_base.c.uid, unsub_base.c.tg_id),
                ~exists().where(
                    ManualBan.user_id == unsub_base.c.uid,
                    (ManualBan.until.is_(None)) | (ManualBan.until > datetime.now(timezone.utc)),
                ),
            )
        )

    elif send_to == "untrial":
        key_user_ids = select(Key.user_id).distinct()
        query = (
            select(distinct(recipient_col))
            .where(~User.id.in_(key_user_ids) & User.trial.in_([0, -1]))
            .where(*tg_filters)
            .where(_not_banned(User.id))
        )

    elif send_to == "cluster":
        query = (
            select(distinct(recipient_col))
            .join(Key, Key.user_id == User.id)
            .join(Server, Key.server_id == Server.cluster_name)
            .where(Server.cluster_name == cluster_name)
            .where(*tg_filters)
            .where(_not_banned(User.id))
        )

    elif send_to == "source":
        query = (
            select(distinct(recipient_col))
            .where(User.source_code == cluster_name)
            .where(*tg_filters)
            .where(_not_banned(User.id))
        )

    elif send_to == "hotleads":
        query = (
            select(distinct(recipient_col))
            .join(Payment, User.id == Payment.user_id)
            .where(Payment.status == "success")
            .where(Payment.amount > 0)
            .where(Payment.payment_system.notin_(PAYMENT_SYSTEMS_EXCLUDED))
            .where(
                not_(exists(select(1).select_from(Key).where(and_(Key.user_id == User.id, Key.expiry_time > now_ms))))
            )
            .where(*tg_filters)
            .where(_not_banned(User.id))
        )

    elif send_to == "trial":
        trial_tariff_subquery = select(Tariff.id).where(Tariff.group_code == "trial")
        query = (
            select(distinct(recipient_col))
            .join(Key, Key.user_id == User.id)
            .where(Key.tariff_id.in_(trial_tariff_subquery))
            .where(*tg_filters)
            .where(_not_banned(User.id))
        )

    elif send_to == "no_email":
        has_email = exists(
            select(1).select_from(Identity).where(and_(Identity.id == User.identity_id, Identity.email.isnot(None)))
        )
        query = select(distinct(recipient_col)).where(not_(has_email)).where(*tg_filters).where(_not_banned(User.id))

    else:
        query = select(distinct(recipient_col)).where(*tg_filters).where(_not_banned(User.id))

    result = await session.execute(query)
    refs = [UserId(row[0]) if canonical else TelegramId(row[0]) for row in result.all()]
    return refs, len(refs)


async def get_broadcast_addresses(session: AsyncSession, user_ids: list[int]) -> dict[int, dict]:
    """Возвращает реальные Telegram-адреса и email выбранных клиентов."""
    if not user_ids:
        return {}
    addresses: dict[int, dict] = {}
    batch_size = 10_000
    for offset in range(0, len(user_ids), batch_size):
        batch = user_ids[offset : offset + batch_size]
        result = await session.execute(
            select(User.id, User.tg_id, Identity.email)
            .outerjoin(Identity, User.identity_id == Identity.id)
            .where(User.id.in_(batch))
        )
        addresses.update({int(row.id): {"tg_id": public_tg_id(row.tg_id), "email": row.email} for row in result.all()})
    return addresses


async def restored_trial_recipients(session, user_ids: list[int]) -> list[UserId]:
    """Отбирает клиентов с доступным пробником и действующим Telegram-чатом."""
    recipients = []
    for start in range(0, len(user_ids), 2000):
        ids = await session.scalars(
            select(User.id).where(
                User.id.in_(user_ids[start : start + 2000]),
                User.trial.in_([0, -1]),
                User.tg_id > 0,
                _not_banned(User.id),
            )
        )
        recipients.extend(UserId(uid) for uid in ids)
    return recipients
