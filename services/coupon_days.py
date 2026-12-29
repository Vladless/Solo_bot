from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from database.access.resolution import UserId
from database.coupons import reserve_coupon_usage
from database.keys import invalidate_key_details, invalidate_keys_list
from database.models import Coupon, Key
from services.errors import LimitExceededError, NotFoundError, ValidationError
from services.keys import normalize_expiry_ms
from services.operations import renew_key_in_cluster


def _available(owner: UserId):
    """Исключает замороженные подписки и неоднозначные идентификаторы панели."""
    other = aliased(Key)
    shared = select(other.client_id).where(other.client_id == Key.client_id, other.user_id != owner).exists()
    return select(Key).where(
        Key.user_id == owner,
        Key.is_frozen.is_not(True),
        Key.client_id != "",
        Key.email != "",
        Key.server_id != "",
        ~shared,
    )


async def get_coupon_key(session: AsyncSession, owner: UserId, client_id: str, *, lock: bool) -> Key:
    """Проверяет доступность подписки и блокирует её при подтверждении."""
    query = _available(owner).where(Key.client_id == client_id).execution_options(populate_existing=True)
    key = await session.scalar(query.with_for_update() if lock else query)
    if key is None:
        raise NotFoundError("Выбранная подписка не найдена или заморожена")
    return key


async def coupon_key_choices(session: AsyncSession, owner: UserId) -> list[dict]:
    """Возвращает только данные для выбора подписки владельца."""
    query = _available(owner).with_only_columns(Key.client_id, Key.alias, Key.email, Key.expiry_time)
    rows = await session.execute(query.order_by(Key.expiry_time.desc(), Key.client_id))
    return [
        {
            "client_id": row.client_id,
            "label": (row.alias or "").strip() or row.email,
            "expiry_time": normalize_expiry_ms(row.expiry_time),
        }
        for row in rows
    ]


async def apply_coupon_days(session: AsyncSession, owner: UserId, coupon: Coupon, key: Key) -> int:
    """Продлевает заблокированную подписку на дни купона без сброса трафика."""
    if key.user_id != owner or key.is_frozen:
        raise NotFoundError("Выбранная подписка не найдена или заморожена")
    days = int(coupon.days or 0)
    if days <= 0 or coupon.percent is not None:
        raise ValidationError("Купон не продлевает подписку")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    expiry = max(now_ms, normalize_expiry_ms(key.expiry_time)) + days * 86_400_000
    async with session.begin_nested():
        if not await reserve_coupon_usage(session, coupon.id, UserId(owner)):
            raise LimitExceededError("Купон уже использован или лимит активаций исчерпан")
        await invalidate_key_details(key.email, session=session)
        try:
            renewed = await renew_key_in_cluster(
                cluster_id=key.server_id,
                client_id=key.client_id,
                email=key.email,
                new_expiry_time=expiry,
                total_gb=0,
                hwid_device_limit=0,
                reset_traffic=False,
                expiry_only=True,
                session=session,
            )
        except Exception as exc:
            raise RuntimeError("Продление по купону не подтверждено") from exc
        if not renewed:
            raise RuntimeError("Продление по купону не подтверждено")
        stored_expiry = await session.scalar(
            select(Key.expiry_time).where(Key.user_id == owner, Key.client_id == key.client_id)
        )
        if stored_expiry != expiry:
            raise RuntimeError("Новый срок подписки не сохранён")
        await invalidate_keys_list(session, UserId(owner))
    return expiry
